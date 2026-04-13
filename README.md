# Scanner Desktop de Fotos/Vídeos Duplicados

Aplicativo desktop em **Python + Tkinter** para localizar duplicados em múltiplos locais (incluindo caminhos de rede montados), com foco em **fotos e vídeos**.

## Recursos implementados

- Varredura de várias pastas ao mesmo tempo (local e rede montada).
- Filtro somente para mídias:
  - Fotos: `jpg`, `jpeg`, `png`, `bmp`, `gif`, `tif`, `tiff`, `webp`, `heic`, `heif`
  - Vídeos: `mp4`, `mov`, `avi`, `mkv`, `wmv`, `m4v`, `webm`, `flv`
- Detecção de duplicados por:
  - **Tamanho + hash SHA-256** (conteúdo exato)
  - **Similaridade perceptual de foto** (opcional)
- Avaliação de qualidade para decidir qual manter:
  - Fotos: resolução e densidade dos dados
  - Vídeos: resolução, bitrate e duração (quando `ffprobe` está disponível)
- Preview da foto selecionada e metadados do arquivo.
- Seleção manual dos arquivos duplicados para mover.
- Proteção do melhor/original sugerido (não permite marcar para remoção).
- Exclusão segura:
  - arquivos marcados são movidos para um **ponto de restauração** (quarentena),
  - nada é apagado definitivamente.
- Aba de recuperação para restaurar arquivos dos pontos criados.

## Instalação

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Execução

```bash
python app.py
```

## Fluxo recomendado

1. Adicione as pastas/caminhos (inclusive storage de rede montado no sistema).
2. Clique em **Iniciar varredura**.
3. Selecione um grupo e use **Selecionar duplicadas sugeridas**.
4. Confira o **preview** e ajuste marcações manualmente.
5. Clique em **Mover selecionadas para restauração**.
6. Caso precise, abra a aba **Recuperação** e restaure um ponto.

## Segurança de dados

- O app **não exclui definitivamente** os arquivos marcados.
- Eles são movidos para `~/.media_restore_points/<id-do-ponto>/files`.
- O manifesto de restauração fica em:
  - `~/.media_restore_points/<id-do-ponto>/manifest.json`
