from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import queue
import shutil
import subprocess
import threading
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

try:
    from PIL import Image, ImageOps, ImageTk
except ImportError:  # pragma: no cover - dependency guard
    Image = None
    ImageOps = None
    ImageTk = None


IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".bmp",
    ".gif",
    ".tif",
    ".tiff",
    ".webp",
    ".heic",
    ".heif",
}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".m4v", ".webm", ".flv"}


def human_size(size: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{size} B"


@dataclass
class MediaInfo:
    path: Path
    kind: str
    size: int
    mtime: float
    sha256: str
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    bit_rate: int | None = None
    a_hash: int | None = None
    quality_score: float = 0.0
    quality_note: str = ""


@dataclass
class DuplicateGroup:
    group_id: str
    mode: str
    items: list[MediaInfo]
    keep_path: Path


class RestoreManager:
    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir or (Path.home() / ".media_restore_points")
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _manifest_path(self, point_id: str) -> Path:
        return self.base_dir / point_id / "manifest.json"

    def create_restore_point(self, paths: Iterable[Path]) -> dict:
        timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        point_id = timestamp
        suffix = 1
        while (self.base_dir / point_id).exists():
            suffix += 1
            point_id = f"{timestamp}-{suffix}"

        point_dir = self.base_dir / point_id
        files_dir = point_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)

        moved: list[dict] = []
        failures: list[dict] = []

        for idx, src in enumerate(paths, start=1):
            try:
                if not src.exists():
                    failures.append({"path": str(src), "error": "Arquivo inexistente."})
                    continue
                target = files_dir / f"{idx:05d}_{src.name}"
                collision = 1
                while target.exists():
                    collision += 1
                    target = files_dir / f"{idx:05d}_{collision}_{src.name}"
                shutil.move(str(src), str(target))
                moved.append(
                    {
                        "original_path": str(src),
                        "quarantine_path": str(target),
                        "moved_at": dt.datetime.now().isoformat(),
                        "restored": False,
                    }
                )
            except Exception as exc:  # pragma: no cover - environment dependent
                failures.append({"path": str(src), "error": str(exc)})

        manifest = {
            "id": point_id,
            "created_at": dt.datetime.now().isoformat(),
            "items": moved,
            "failures": failures,
        }
        self._manifest_path(point_id).write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return {"point_id": point_id, "moved_count": len(moved), "failures": failures}

    def list_restore_points(self) -> list[dict]:
        points: list[dict] = []
        for manifest_file in sorted(self.base_dir.glob("*/manifest.json"), reverse=True):
            try:
                manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            items = manifest.get("items", [])
            restored_count = sum(1 for item in items if item.get("restored"))
            pending_count = sum(
                1
                for item in items
                if not item.get("restored") and Path(item.get("quarantine_path", "")).exists()
            )
            points.append(
                {
                    "id": manifest.get("id", manifest_file.parent.name),
                    "created_at": manifest.get("created_at", ""),
                    "total": len(items),
                    "restored": restored_count,
                    "pending": pending_count,
                }
            )
        return points

    def get_manifest(self, point_id: str) -> dict | None:
        manifest_path = self._manifest_path(point_id)
        if not manifest_path.exists():
            return None
        return json.loads(manifest_path.read_text(encoding="utf-8"))

    def restore_point(self, point_id: str) -> dict:
        manifest = self.get_manifest(point_id)
        if not manifest:
            return {"restored_count": 0, "failures": [{"error": "Manifesto não encontrado."}]}

        restored_count = 0
        failures = []
        for item in manifest.get("items", []):
            if item.get("restored"):
                continue
            quarantine_path = Path(item.get("quarantine_path", ""))
            original_path = Path(item.get("original_path", ""))
            try:
                if not quarantine_path.exists():
                    failures.append(
                        {
                            "path": str(original_path),
                            "error": f"Arquivo ausente na quarentena: {quarantine_path}",
                        }
                    )
                    continue
                original_path.parent.mkdir(parents=True, exist_ok=True)
                target = original_path
                if target.exists():
                    target = target.with_name(f"{target.stem}.restored{target.suffix}")
                shutil.move(str(quarantine_path), str(target))
                item["restored"] = True
                item["restored_to"] = str(target)
                item["restored_at"] = dt.datetime.now().isoformat()
                restored_count += 1
            except Exception as exc:  # pragma: no cover - environment dependent
                failures.append({"path": str(original_path), "error": str(exc)})

        self._manifest_path(point_id).write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return {"restored_count": restored_count, "failures": failures}


class DisjointSet:
    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def find(self, item: int) -> int:
        self.parent.setdefault(item, item)
        if self.parent[item] != item:
            self.parent[item] = self.find(self.parent[item])
        return self.parent[item]

    def union(self, left: int, right: int) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root != right_root:
            self.parent[right_root] = left_root


class MediaScanner:
    def __init__(
        self,
        compare_similar_images: bool = True,
        progress_cb: Callable[[int, str], None] | None = None,
    ) -> None:
        self.compare_similar_images = compare_similar_images
        self.progress_cb = progress_cb
        self._cache: dict[Path, MediaInfo] = {}

    def _announce(self, progress: int, message: str) -> None:
        if self.progress_cb:
            self.progress_cb(progress, message)

    def scan(self, roots: list[Path]) -> tuple[list[DuplicateGroup], int]:
        valid_roots = [path for path in roots if path.exists()]
        if not valid_roots:
            return [], 0

        self._announce(2, "Listando mídias (fotos/vídeos)...")
        media_files = self._collect_media_files(valid_roots)
        if not media_files:
            self._announce(100, "Nenhum arquivo de mídia encontrado.")
            return [], 0

        self._announce(15, f"{len(media_files)} arquivos de mídia encontrados.")
        exact_groups = self._find_exact_duplicates(media_files)
        similar_groups: list[DuplicateGroup] = []

        if self.compare_similar_images:
            image_files = [path for path in media_files if path.suffix.lower() in IMAGE_EXTENSIONS]
            similar_groups = self._find_similar_images(image_files)

        groups = exact_groups + similar_groups
        groups.sort(key=lambda group: len(group.items), reverse=True)
        self._announce(100, f"Varredura concluída: {len(groups)} grupos de duplicatas.")
        return groups, len(media_files)

    def _collect_media_files(self, roots: list[Path]) -> list[Path]:
        files: list[Path] = []
        for root in roots:
            for dirpath, _, filenames in os.walk(root):
                for filename in filenames:
                    path = Path(dirpath) / filename
                    ext = path.suffix.lower()
                    if ext in IMAGE_EXTENSIONS or ext in VIDEO_EXTENSIONS:
                        files.append(path)
        return files

    def _find_exact_duplicates(self, files: list[Path]) -> list[DuplicateGroup]:
        self._announce(20, "Agrupando por tamanho para hash exato...")
        by_size: dict[int, list[Path]] = defaultdict(list)
        for path in files:
            try:
                by_size[path.stat().st_size].append(path)
            except OSError:
                continue

        candidates = [path for group in by_size.values() if len(group) > 1 for path in group]
        if not candidates:
            return []

        self._announce(25, f"Calculando hash SHA-256 em {len(candidates)} arquivos...")
        by_hash: dict[str, list[Path]] = defaultdict(list)
        total = len(candidates)
        for idx, path in enumerate(candidates, start=1):
            file_hash = self._hash_file(path)
            if file_hash:
                by_hash[file_hash].append(path)
            if idx % 20 == 0 or idx == total:
                progress = 25 + int((idx / total) * 35)
                self._announce(progress, f"Hash exato: {idx}/{total} arquivos processados.")

        groups: list[DuplicateGroup] = []
        for group_idx, paths in enumerate((v for v in by_hash.values() if len(v) > 1), start=1):
            infos = [self._media_info(path, sha256_hint=self._hash_file(path)) for path in paths]
            infos = [info for info in infos if info is not None]
            if len(infos) < 2:
                continue
            keep = self._choose_keep(infos)
            groups.append(
                DuplicateGroup(
                    group_id=f"exact-{group_idx}",
                    mode="conteudo-exato",
                    items=infos,
                    keep_path=keep.path,
                )
            )
        return groups

    def _find_similar_images(self, image_files: list[Path]) -> list[DuplicateGroup]:
        if len(image_files) < 2 or Image is None:
            return []

        self._announce(62, "Gerando assinatura perceptual das fotos...")
        infos: list[MediaInfo] = []
        for idx, path in enumerate(image_files, start=1):
            info = self._media_info(path)
            if info and info.a_hash is not None:
                infos.append(info)
            if idx % 25 == 0 or idx == len(image_files):
                progress = 62 + int((idx / len(image_files)) * 20)
                self._announce(progress, f"Assinatura de foto: {idx}/{len(image_files)}")

        if len(infos) < 2:
            return []

        buckets: dict[int, list[int]] = defaultdict(list)
        for idx, info in enumerate(infos):
            prefix = info.a_hash >> 52
            buckets[prefix].append(idx)

        dsu = DisjointSet()
        bucket_items = list(buckets.values())
        total_buckets = len(bucket_items)
        for bucket_idx, indexes in enumerate(bucket_items, start=1):
            for i, left_idx in enumerate(indexes):
                for right_idx in indexes[i + 1 :]:
                    left = infos[left_idx]
                    right = infos[right_idx]
                    if self._looks_similar(left, right):
                        dsu.union(left_idx, right_idx)
            if bucket_idx % 10 == 0 or bucket_idx == total_buckets:
                progress = 82 + int((bucket_idx / max(total_buckets, 1)) * 12)
                self._announce(progress, f"Comparando fotos similares: {bucket_idx}/{total_buckets}")

        grouped: dict[int, list[MediaInfo]] = defaultdict(list)
        for idx, info in enumerate(infos):
            grouped[dsu.find(idx)].append(info)

        groups: list[DuplicateGroup] = []
        group_idx = 1
        for members in grouped.values():
            if len(members) < 2:
                continue
            hashes = {member.sha256 for member in members if member.sha256}
            if len(hashes) == 1:
                # Já foi capturado como duplicata exata.
                continue
            keep = self._choose_keep(members)
            groups.append(
                DuplicateGroup(
                    group_id=f"similar-{group_idx}",
                    mode="foto-similar",
                    items=members,
                    keep_path=keep.path,
                )
            )
            group_idx += 1
        return groups

    def _hash_file(self, path: Path) -> str:
        try:
            digest = hashlib.sha256()
            with path.open("rb") as file:
                while chunk := file.read(1024 * 1024):
                    digest.update(chunk)
            return digest.hexdigest()
        except OSError:
            return ""

    def _media_info(self, path: Path, sha256_hint: str | None = None) -> MediaInfo | None:
        cached = self._cache.get(path)
        if cached:
            if sha256_hint and not cached.sha256:
                cached.sha256 = sha256_hint
            return cached

        try:
            stat = path.stat()
        except OSError:
            return None

        kind = "image" if path.suffix.lower() in IMAGE_EXTENSIONS else "video"
        info = MediaInfo(
            path=path,
            kind=kind,
            size=stat.st_size,
            mtime=stat.st_mtime,
            sha256=sha256_hint or self._hash_file(path),
        )

        if kind == "image":
            self._fill_image_info(info)
        else:
            self._fill_video_info(info)

        self._cache[path] = info
        return info

    def _fill_image_info(self, info: MediaInfo) -> None:
        if Image is None:
            info.quality_score = float(info.size)
            info.quality_note = f"Tamanho: {human_size(info.size)}"
            return
        try:
            with Image.open(info.path) as img:
                if ImageOps is not None:
                    img = ImageOps.exif_transpose(img)
                info.width, info.height = img.size
                info.a_hash = self._average_hash(img)
        except Exception:
            info.quality_score = float(info.size)
            info.quality_note = f"Tamanho: {human_size(info.size)}"
            return

        megapixels = (info.width * info.height) / 1_000_000 if info.width and info.height else 0
        density = info.size / max((info.width or 1) * (info.height or 1), 1)
        info.quality_score = megapixels * 100 + density
        info.quality_note = f"{info.width}x{info.height} ({megapixels:.2f} MP)"

    def _fill_video_info(self, info: MediaInfo) -> None:
        metadata = self._ffprobe(info.path)
        if metadata:
            info.width = metadata.get("width")
            info.height = metadata.get("height")
            info.duration = metadata.get("duration")
            info.bit_rate = metadata.get("bit_rate")
            pixels = float((info.width or 0) * (info.height or 0))
            bit_component = float(info.bit_rate or 0) / 10_000
            info.quality_score = (pixels / 1000) + bit_component + (info.size / 500000)
            details = []
            if info.width and info.height:
                details.append(f"{info.width}x{info.height}")
            if info.duration:
                details.append(f"{info.duration:.1f}s")
            if info.bit_rate:
                details.append(f"{int(info.bit_rate / 1000)} kbps")
            info.quality_note = " | ".join(details) if details else f"Tamanho: {human_size(info.size)}"
            return
        info.quality_score = float(info.size) / 1024
        info.quality_note = f"Tamanho: {human_size(info.size)}"

    def _ffprobe(self, path: Path) -> dict | None:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,bit_rate",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(path),
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        try:
            payload = json.loads(result.stdout or "{}")
        except json.JSONDecodeError:
            return None
        stream = (payload.get("streams") or [{}])[0]
        fmt = payload.get("format") or {}
        duration = None
        try:
            duration = float(fmt.get("duration")) if fmt.get("duration") else None
        except (TypeError, ValueError):
            duration = None
        bit_rate = stream.get("bit_rate")
        if bit_rate is None:
            bit_rate = fmt.get("bit_rate")
        try:
            bit_rate_int = int(bit_rate) if bit_rate else None
        except (TypeError, ValueError):
            bit_rate_int = None
        return {
            "width": stream.get("width"),
            "height": stream.get("height"),
            "duration": duration,
            "bit_rate": bit_rate_int,
        }

    @staticmethod
    def _average_hash(img: Image.Image) -> int:
        grayscale = img.convert("L").resize((8, 8))
        pixels = list(grayscale.getdata())
        avg = sum(pixels) / len(pixels)
        value = 0
        for pixel in pixels:
            value = (value << 1) | int(pixel >= avg)
        return value

    @staticmethod
    def _looks_similar(left: MediaInfo, right: MediaInfo) -> bool:
        if left.a_hash is None or right.a_hash is None:
            return False

        if left.width and left.height and right.width and right.height:
            left_ratio = left.width / max(left.height, 1)
            right_ratio = right.width / max(right.height, 1)
            if abs(left_ratio - right_ratio) > 0.25:
                return False

        hamming = (left.a_hash ^ right.a_hash).bit_count()
        size_ratio = min(left.size, right.size) / max(left.size, right.size)
        return hamming <= 6 and size_ratio > 0.35

    @staticmethod
    def _choose_keep(items: list[MediaInfo]) -> MediaInfo:
        return max(items, key=lambda item: (item.quality_score, -item.mtime, item.size))


class DuplicateScannerApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Scanner de Duplicados (Fotos e Vídeos)")
        self.geometry("1320x820")
        self.minsize(1080, 700)

        self.restore_manager = RestoreManager()
        self.scan_queue: queue.Queue = queue.Queue()
        self.scan_thread: threading.Thread | None = None
        self.groups: list[DuplicateGroup] = []
        self.group_map: dict[str, DuplicateGroup] = {}
        self.info_map: dict[Path, MediaInfo] = {}
        self.selection_map: dict[Path, bool] = {}
        self.preview_image = None

        self.similar_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="Pronto para varrer pastas locais ou de rede.")
        self.progress_var = tk.IntVar(value=0)
        self.scanned_count_var = tk.StringVar(value="Arquivos analisados: 0")

        self._build_ui()
        self.refresh_restore_points()

    def _build_ui(self) -> None:
        notebook = ttk.Notebook(self)
        notebook.pack(fill=tk.BOTH, expand=True)

        scan_tab = ttk.Frame(notebook)
        restore_tab = ttk.Frame(notebook)
        notebook.add(scan_tab, text="Varredura")
        notebook.add(restore_tab, text="Recuperação")

        self._build_scan_tab(scan_tab)
        self._build_restore_tab(restore_tab)

    def _build_scan_tab(self, parent: ttk.Frame) -> None:
        root_frame = ttk.Frame(parent, padding=8)
        root_frame.pack(fill=tk.BOTH, expand=True)

        dirs_frame = ttk.LabelFrame(root_frame, text="Locais para escanear (local e rede)")
        dirs_frame.pack(fill=tk.X, pady=(0, 8))

        self.paths_listbox = tk.Listbox(dirs_frame, height=5)
        self.paths_listbox.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0), pady=8)
        list_scroll = ttk.Scrollbar(dirs_frame, orient=tk.VERTICAL, command=self.paths_listbox.yview)
        list_scroll.pack(side=tk.LEFT, fill=tk.Y, pady=8)
        self.paths_listbox.configure(yscrollcommand=list_scroll.set)

        controls = ttk.Frame(dirs_frame)
        controls.pack(side=tk.LEFT, fill=tk.Y, padx=8, pady=8)
        ttk.Button(controls, text="Adicionar pasta", command=self.add_directory).pack(fill=tk.X, pady=2)
        ttk.Button(controls, text="Adicionar caminho", command=self.add_manual_path).pack(fill=tk.X, pady=2)
        ttk.Button(controls, text="Remover selecionada", command=self.remove_directory).pack(fill=tk.X, pady=2)
        ttk.Button(controls, text="Limpar lista", command=self.clear_directories).pack(fill=tk.X, pady=2)

        options_frame = ttk.Frame(root_frame)
        options_frame.pack(fill=tk.X, pady=(0, 8))
        ttk.Checkbutton(
            options_frame,
            text="Comparar também fotos similares (qualidade diferente)",
            variable=self.similar_var,
        ).pack(side=tk.LEFT)
        self.scan_button = ttk.Button(options_frame, text="Iniciar varredura", command=self.start_scan)
        self.scan_button.pack(side=tk.RIGHT)

        progress_frame = ttk.Frame(root_frame)
        progress_frame.pack(fill=tk.X, pady=(0, 8))
        self.progress = ttk.Progressbar(progress_frame, variable=self.progress_var, maximum=100)
        self.progress.pack(fill=tk.X, expand=True, side=tk.LEFT, padx=(0, 8))
        ttk.Label(progress_frame, textvariable=self.status_var).pack(side=tk.LEFT)

        stats_frame = ttk.Frame(root_frame)
        stats_frame.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(stats_frame, textvariable=self.scanned_count_var).pack(side=tk.LEFT)

        split = ttk.Panedwindow(root_frame, orient=tk.HORIZONTAL)
        split.pack(fill=tk.BOTH, expand=True)

        groups_frame = ttk.LabelFrame(split, text="Grupos de duplicatas")
        files_frame = ttk.LabelFrame(split, text="Arquivos e preview")
        split.add(groups_frame, weight=1)
        split.add(files_frame, weight=3)

        self.groups_tree = ttk.Treeview(
            groups_frame,
            columns=("mode", "count", "keep"),
            show="headings",
            height=18,
        )
        self.groups_tree.heading("mode", text="Tipo")
        self.groups_tree.heading("count", text="Qtd")
        self.groups_tree.heading("keep", text="Melhor arquivo (mantido)")
        self.groups_tree.column("mode", width=120, anchor=tk.W)
        self.groups_tree.column("count", width=50, anchor=tk.CENTER)
        self.groups_tree.column("keep", width=250, anchor=tk.W)
        self.groups_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(8, 0), pady=8)
        groups_scroll = ttk.Scrollbar(groups_frame, orient=tk.VERTICAL, command=self.groups_tree.yview)
        groups_scroll.pack(side=tk.LEFT, fill=tk.Y, pady=8)
        self.groups_tree.configure(yscrollcommand=groups_scroll.set)
        self.groups_tree.bind("<<TreeviewSelect>>", self.on_group_selected)

        files_root = ttk.Frame(files_frame)
        files_root.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        self.files_tree = ttk.Treeview(
            files_root,
            columns=("selected", "name", "kind", "size", "quality", "status", "path"),
            show="headings",
            height=14,
        )
        self.files_tree.heading("selected", text="Mover?")
        self.files_tree.heading("name", text="Arquivo")
        self.files_tree.heading("kind", text="Tipo")
        self.files_tree.heading("size", text="Tamanho")
        self.files_tree.heading("quality", text="Qualidade")
        self.files_tree.heading("status", text="Sugestão")
        self.files_tree.heading("path", text="Caminho")
        self.files_tree.column("selected", width=70, anchor=tk.CENTER)
        self.files_tree.column("name", width=230, anchor=tk.W)
        self.files_tree.column("kind", width=70, anchor=tk.CENTER)
        self.files_tree.column("size", width=90, anchor=tk.E)
        self.files_tree.column("quality", width=220, anchor=tk.W)
        self.files_tree.column("status", width=140, anchor=tk.W)
        self.files_tree.column("path", width=0, stretch=False)
        self.files_tree.pack(fill=tk.BOTH, expand=True, side=tk.LEFT)
        files_scroll = ttk.Scrollbar(files_root, orient=tk.VERTICAL, command=self.files_tree.yview)
        files_scroll.pack(side=tk.LEFT, fill=tk.Y)
        self.files_tree.configure(yscrollcommand=files_scroll.set)
        self.files_tree.bind("<Double-1>", self.toggle_row_selection)
        self.files_tree.bind("<<TreeviewSelect>>", self.on_file_selected)

        buttons_frame = ttk.Frame(files_frame)
        buttons_frame.pack(fill=tk.X, padx=8, pady=(0, 8))
        ttk.Button(buttons_frame, text="Selecionar duplicadas sugeridas", command=self.select_recommended).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(buttons_frame, text="Desmarcar grupo", command=self.clear_group_selection).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(buttons_frame, text="Mover selecionadas para restauração", command=self.move_selected).pack(side=tk.LEFT)

        preview_frame = ttk.LabelFrame(files_frame, text="Preview do arquivo selecionado")
        preview_frame.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        self.preview_label = ttk.Label(preview_frame, text="Selecione um arquivo para visualizar.")
        self.preview_label.pack(fill=tk.BOTH, expand=True, pady=6)
        self.preview_text = tk.Text(preview_frame, height=5, wrap=tk.WORD)
        self.preview_text.pack(fill=tk.X, expand=False, padx=6, pady=(0, 6))
        self.preview_text.configure(state=tk.DISABLED)

    def _build_restore_tab(self, parent: ttk.Frame) -> None:
        root = ttk.Frame(parent, padding=8)
        root.pack(fill=tk.BOTH, expand=True)

        top = ttk.Frame(root)
        top.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(top, text="Atualizar pontos de restauração", command=self.refresh_restore_points).pack(side=tk.LEFT)
        ttk.Button(top, text="Restaurar ponto selecionado", command=self.restore_selected_point).pack(side=tk.LEFT, padx=8)

        self.restore_tree = ttk.Treeview(
            root,
            columns=("id", "created", "total", "restored", "pending"),
            show="headings",
            height=16,
        )
        self.restore_tree.heading("id", text="ID")
        self.restore_tree.heading("created", text="Data")
        self.restore_tree.heading("total", text="Arquivos")
        self.restore_tree.heading("restored", text="Restaurados")
        self.restore_tree.heading("pending", text="Pendentes")
        self.restore_tree.column("id", width=180, anchor=tk.W)
        self.restore_tree.column("created", width=200, anchor=tk.W)
        self.restore_tree.column("total", width=90, anchor=tk.CENTER)
        self.restore_tree.column("restored", width=90, anchor=tk.CENTER)
        self.restore_tree.column("pending", width=90, anchor=tk.CENTER)
        self.restore_tree.pack(fill=tk.BOTH, expand=True, side=tk.LEFT)
        restore_scroll = ttk.Scrollbar(root, orient=tk.VERTICAL, command=self.restore_tree.yview)
        restore_scroll.pack(fill=tk.Y, side=tk.LEFT)
        self.restore_tree.configure(yscrollcommand=restore_scroll.set)
        self.restore_tree.bind("<<TreeviewSelect>>", self.show_restore_details)

        detail_frame = ttk.LabelFrame(root, text="Detalhes do ponto selecionado")
        detail_frame.pack(fill=tk.BOTH, expand=False, pady=(8, 0))
        self.restore_detail_text = tk.Text(detail_frame, height=10, wrap=tk.WORD)
        self.restore_detail_text.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        self.restore_detail_text.configure(state=tk.DISABLED)

    def add_directory(self) -> None:
        selected = filedialog.askdirectory(title="Escolha a pasta para varredura")
        if selected:
            self.paths_listbox.insert(tk.END, selected)

    def add_manual_path(self) -> None:
        path = simpledialog.askstring(
            "Adicionar caminho",
            "Informe o caminho local ou de rede montada para varredura:",
            parent=self,
        )
        if path:
            self.paths_listbox.insert(tk.END, path)

    def remove_directory(self) -> None:
        selection = self.paths_listbox.curselection()
        for index in reversed(selection):
            self.paths_listbox.delete(index)

    def clear_directories(self) -> None:
        self.paths_listbox.delete(0, tk.END)

    def start_scan(self) -> None:
        if self.scan_thread and self.scan_thread.is_alive():
            messagebox.showinfo("Varredura em andamento", "Aguarde a varredura atual terminar.")
            return

        paths = [Path(self.paths_listbox.get(i)) for i in range(self.paths_listbox.size())]
        if not paths:
            messagebox.showwarning("Sem pastas", "Adicione ao menos uma pasta para escanear.")
            return

        self.groups.clear()
        self.group_map.clear()
        self.info_map.clear()
        self.selection_map.clear()
        self.groups_tree.delete(*self.groups_tree.get_children())
        self.files_tree.delete(*self.files_tree.get_children())
        self.progress_var.set(0)
        self.status_var.set("Iniciando varredura...")
        self.scan_button.configure(state=tk.DISABLED)

        self.scan_thread = threading.Thread(
            target=self._scan_worker,
            args=(paths, self.similar_var.get()),
            daemon=True,
        )
        self.scan_thread.start()
        self.after(120, self._poll_scan_queue)

    def _scan_worker(self, paths: list[Path], compare_similar: bool) -> None:
        scanner = MediaScanner(
            compare_similar_images=compare_similar,
            progress_cb=lambda p, m: self.scan_queue.put(("progress", p, m)),
        )
        try:
            groups, scanned_count = scanner.scan(paths)
            self.scan_queue.put(("done", groups, scanned_count))
        except Exception as exc:  # pragma: no cover - runtime safety
            self.scan_queue.put(("error", str(exc)))

    def _poll_scan_queue(self) -> None:
        done = False
        while not self.scan_queue.empty():
            event = self.scan_queue.get()
            kind = event[0]
            if kind == "progress":
                _, progress, text = event
                self.progress_var.set(progress)
                self.status_var.set(text)
            elif kind == "done":
                _, groups, scanned_count = event
                self.groups = groups
                self.scanned_count_var.set(f"Arquivos analisados: {scanned_count}")
                self._populate_groups()
                self.status_var.set(f"Concluído: {len(groups)} grupos de duplicatas.")
                done = True
            elif kind == "error":
                _, error_text = event
                messagebox.showerror("Erro na varredura", error_text)
                self.status_var.set("Falha na varredura.")
                done = True

        if done or not (self.scan_thread and self.scan_thread.is_alive()):
            self.scan_button.configure(state=tk.NORMAL)
            return
        self.after(120, self._poll_scan_queue)

    def _populate_groups(self) -> None:
        self.groups_tree.delete(*self.groups_tree.get_children())
        for idx, group in enumerate(self.groups, start=1):
            group_key = f"group-{idx}"
            self.group_map[group_key] = group
            keep_name = group.keep_path.name
            self.groups_tree.insert("", tk.END, iid=group_key, values=(group.mode, len(group.items), keep_name))
            for info in group.items:
                self.info_map[info.path] = info
                self.selection_map.setdefault(info.path, False)
        if self.groups:
            self.groups_tree.selection_set("group-1")
            self.on_group_selected()

    def on_group_selected(self, _event=None) -> None:
        selected = self.groups_tree.selection()
        if not selected:
            return
        group = self.group_map.get(selected[0])
        if not group:
            return

        self.files_tree.delete(*self.files_tree.get_children())
        ordered = sorted(group.items, key=lambda i: (i.path != group.keep_path, -i.quality_score))
        for idx, info in enumerate(ordered, start=1):
            recommended = info.path != group.keep_path
            status = "Manter original" if info.path == group.keep_path else "Pode mover"
            selected_text = "Sim" if self.selection_map.get(info.path) else "Não"
            self.files_tree.insert(
                "",
                tk.END,
                iid=f"file-{idx}",
                values=(
                    selected_text,
                    info.path.name,
                    "Foto" if info.kind == "image" else "Vídeo",
                    human_size(info.size),
                    info.quality_note,
                    status if recommended else "Original selecionado para manter",
                    str(info.path),
                ),
            )

    def _selected_group(self) -> DuplicateGroup | None:
        selected = self.groups_tree.selection()
        if not selected:
            return None
        return self.group_map.get(selected[0])

    def toggle_row_selection(self, event) -> None:
        row_id = self.files_tree.identify_row(event.y)
        if not row_id:
            return
        path_value = self.files_tree.set(row_id, "path")
        if not path_value:
            return
        path = Path(path_value)
        group = self._selected_group()
        if group and path == group.keep_path:
            messagebox.showinfo("Proteção", "O arquivo original sugerido para manter não pode ser marcado.")
            return
        current = self.selection_map.get(path, False)
        self.selection_map[path] = not current
        self.files_tree.set(row_id, "selected", "Sim" if not current else "Não")

    def select_recommended(self) -> None:
        group = self._selected_group()
        if not group:
            return
        for info in group.items:
            self.selection_map[info.path] = info.path != group.keep_path
        self.on_group_selected()

    def clear_group_selection(self) -> None:
        group = self._selected_group()
        if not group:
            return
        for info in group.items:
            self.selection_map[info.path] = False
        self.on_group_selected()

    def on_file_selected(self, _event=None) -> None:
        selected = self.files_tree.selection()
        if not selected:
            return
        row_id = selected[0]
        file_path = self.files_tree.set(row_id, "path")
        if not file_path:
            return
        self.show_preview(Path(file_path))

    def show_preview(self, path: Path) -> None:
        info = self.info_map.get(path)
        detail_lines = [f"Caminho: {path}", f"Tamanho: {human_size(path.stat().st_size) if path.exists() else 'n/a'}"]
        if info:
            if info.width and info.height:
                detail_lines.append(f"Resolução: {info.width}x{info.height}")
            if info.duration:
                detail_lines.append(f"Duração: {info.duration:.1f}s")
            if info.bit_rate:
                detail_lines.append(f"Bitrate: {int(info.bit_rate / 1000)} kbps")
            detail_lines.append(f"Qualidade calculada: {info.quality_score:.2f}")
            detail_lines.append(f"Critério: {info.quality_note}")

        if path.suffix.lower() in IMAGE_EXTENSIONS and Image is not None and ImageTk is not None:
            try:
                with Image.open(path) as img:
                    if ImageOps is not None:
                        img = ImageOps.exif_transpose(img)
                    img.thumbnail((460, 280))
                    self.preview_image = ImageTk.PhotoImage(img.copy())
                self.preview_label.configure(image=self.preview_image, text="")
            except Exception:
                self.preview_label.configure(image="", text="Não foi possível gerar preview da imagem.")
        else:
            self.preview_label.configure(
                image="",
                text="Preview visual disponível apenas para fotos.\nVídeos exibem metadados.",
            )

        self.preview_text.configure(state=tk.NORMAL)
        self.preview_text.delete("1.0", tk.END)
        self.preview_text.insert("1.0", "\n".join(detail_lines))
        self.preview_text.configure(state=tk.DISABLED)

    def move_selected(self) -> None:
        selected_paths = [path for path, selected in self.selection_map.items() if selected]
        if not selected_paths:
            messagebox.showinfo("Nenhum arquivo marcado", "Marque os arquivos duplicados para mover.")
            return

        proceed = messagebox.askyesno(
            "Confirmar movimentação",
            "Os arquivos marcados serão movidos para um ponto de restauração.\n"
            "Eles NÃO serão excluídos definitivamente. Deseja continuar?",
        )
        if not proceed:
            return

        result = self.restore_manager.create_restore_point(selected_paths)
        for path in selected_paths:
            self.selection_map[path] = False

        self._prune_missing_files()
        self.on_group_selected()
        self.refresh_restore_points()

        message = (
            f"Ponto de restauração criado: {result['point_id']}\n"
            f"Arquivos movidos: {result['moved_count']}"
        )
        if result["failures"]:
            message += f"\nFalhas: {len(result['failures'])}"
        messagebox.showinfo("Processo concluído", message)

    def _prune_missing_files(self) -> None:
        filtered_groups: list[DuplicateGroup] = []
        for group in self.groups:
            existing_items = [item for item in group.items if item.path.exists()]
            if len(existing_items) < 2:
                continue
            keep = MediaScanner._choose_keep(existing_items)
            filtered_groups.append(
                DuplicateGroup(
                    group_id=group.group_id,
                    mode=group.mode,
                    items=existing_items,
                    keep_path=keep.path,
                )
            )
        self.groups = filtered_groups
        self.group_map.clear()
        self.info_map = {item.path: item for group in self.groups for item in group.items}
        self._populate_groups()

    def refresh_restore_points(self) -> None:
        self.restore_tree.delete(*self.restore_tree.get_children())
        points = self.restore_manager.list_restore_points()
        for point in points:
            self.restore_tree.insert(
                "",
                tk.END,
                iid=point["id"],
                values=(
                    point["id"],
                    point["created_at"],
                    point["total"],
                    point["restored"],
                    point["pending"],
                ),
            )

    def show_restore_details(self, _event=None) -> None:
        selected = self.restore_tree.selection()
        if not selected:
            return
        manifest = self.restore_manager.get_manifest(selected[0])
        if not manifest:
            return

        lines = [
            f"ID: {manifest.get('id', '')}",
            f"Criado em: {manifest.get('created_at', '')}",
            f"Arquivos: {len(manifest.get('items', []))}",
            "",
        ]
        for item in manifest.get("items", []):
            state = "restaurado" if item.get("restored") else "na quarentena"
            lines.append(f"- {item.get('original_path', '')} [{state}]")

        self.restore_detail_text.configure(state=tk.NORMAL)
        self.restore_detail_text.delete("1.0", tk.END)
        self.restore_detail_text.insert("1.0", "\n".join(lines))
        self.restore_detail_text.configure(state=tk.DISABLED)

    def restore_selected_point(self) -> None:
        selected = self.restore_tree.selection()
        if not selected:
            messagebox.showinfo("Sem seleção", "Selecione um ponto de restauração.")
            return
        point_id = selected[0]
        proceed = messagebox.askyesno(
            "Restaurar arquivos",
            f"Deseja restaurar todos os arquivos do ponto {point_id}?",
        )
        if not proceed:
            return
        result = self.restore_manager.restore_point(point_id)
        message = f"Arquivos restaurados: {result['restored_count']}"
        if result["failures"]:
            message += f"\nFalhas: {len(result['failures'])}"
        messagebox.showinfo("Restauração concluída", message)
        self.refresh_restore_points()
        self.show_restore_details()


def main() -> None:
    if Image is None:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "Dependência ausente",
            "Pillow não encontrado. Instale com: pip install -r requirements.txt",
        )
        root.destroy()
        return
    app = DuplicateScannerApp()
    app.mainloop()


if __name__ == "__main__":
    main()
