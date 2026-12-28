#!/usr/bin/env bash
# Встановлення pns-mcp на macOS і Linux: у Терміналі набери «bash » і перетягни сюди цей файл.
# Запуск з новішої теки оновлює програму: логін і налаштування лишаються.
set -euo pipefail
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export UV_PYTHON_PREFERENCE=only-managed      # свій Python: чужий можуть оновити чи видалити
trap 'printf "\nНе вийшло. Перевір інтернет і запусти ще раз. Не допомогло — скинь цей текст тому, хто допомагає.\n"' ERR

if ! command -v uv >/dev/null; then
  echo "Ставлю uv: він принесе і Python…"
  url=https://astral.sh/uv/install.sh
  if command -v curl >/dev/null; then curl -LsSf "$url"; else wget -qO- "$url"; fi | sh
fi

echo "Встановлюю pns-mcp, це до хвилини…"
versions=$(mktemp)                            # рівно ті версії бібліотек, з якими пройшли тести
uv export --quiet --frozen --no-dev --no-emit-project --no-hashes --output-file "$versions"
uv tool install --quiet --force --reinstall-package pns-mcp --python 3.12 --constraints "$versions" .
rm -f "$versions"

"$(uv tool dir --bin)/pns-mcp-setup" --from "$PWD" "$@"
