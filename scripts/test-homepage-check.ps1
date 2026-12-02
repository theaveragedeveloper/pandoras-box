$base = "http://127.0.0.1:8899"
$page = (curl.exe -s "$base/" --max-time 10) -join "`n"
Write-Host ("len=" + $page.Length)
Write-Host ("match=" + ($page -match [regex]::Escape("site-header.compact")))
Write-Host ("contains=" + $page.Contains("site-header.compact"))
Write-Host ("notmatch=" + ($page -notmatch [regex]::Escape("site-header.compact")))
