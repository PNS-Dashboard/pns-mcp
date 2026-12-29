# Встановлення pns-mcp на Windows. Запускає його install.cmd, подвійним кліком.
# Запуск з новішої теки оновлює програму: логін і налаштування лишаються.
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:PATH = (Join-Path $HOME '.local/bin') + [IO.Path]::PathSeparator + $env:PATH
$env:UV_PYTHON_PREFERENCE = 'only-managed'    # свій Python: чужий можуть оновити чи видалити

function Invoke-Uv {
    & uv @args
    if ($LASTEXITCODE) { throw "uv завершився з кодом $LASTEXITCODE" }
}

try {
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Write-Host 'Ставлю uv: він принесе і Python…'
        powershell -NoProfile -ExecutionPolicy Bypass -Command 'irm https://astral.sh/uv/install.ps1 | iex'
    }

    while (Get-Process -Name 'pns-mcp' -ErrorAction SilentlyContinue) {
        Write-Host "`npns-mcp зараз працює в застосунку, і Windows не дасть його замінити."
        Write-Host 'Закрий застосунок повністю (Claude: правою кнопкою на значок біля годинника, потім Quit).'
        if ([Console]::IsInputRedirected) { throw "закрий застосунок і двічі клацни $PSScriptRoot\install.cmd" }
        Read-Host 'Закрив? Натисни Enter' | Out-Null
    }

    Write-Host 'Встановлюю pns-mcp, це до хвилини…'
    $versions = [IO.Path]::GetTempFileName()  # рівно ті версії бібліотек, з якими пройшли тести
    Invoke-Uv export --quiet --frozen --no-dev --no-emit-project --no-hashes --output-file $versions
    Invoke-Uv tool install --quiet --force --reinstall-package pns-mcp --python 3.12 --constraints $versions .
    Remove-Item -LiteralPath $versions

    & (Join-Path (Invoke-Uv tool dir --bin) 'pns-mcp-setup') --from $PSScriptRoot @args
    exit $LASTEXITCODE
} catch {
    Write-Host "`nНе вийшло: $_"
    Write-Host 'Перевір інтернет і запусти install.cmd ще раз. Не допомогло: скинь цей текст тому, хто допомагає.'
    exit 1
}
