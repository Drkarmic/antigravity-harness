param([string]$PromptPath, [string]$OutFile)
$agy = Join-Path $env:LOCALAPPDATA 'agy\bin\agy.exe'
$prompt = Get-Content -LiteralPath $PromptPath -Raw -Encoding UTF8
& $agy -p $prompt --dangerously-skip-permissions --output-format stream-json --print-timeout 420s *> $OutFile
"EXIT=$LASTEXITCODE" | Add-Content -LiteralPath $OutFile
