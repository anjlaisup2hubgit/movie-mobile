# Updates the YouTube cookies that movie-mobile.vercel.app uses, with no redeploy.
#
# 1. In Firefox, be signed in to your spare YouTube account.
# 2. From this folder, run:
#      powershell -ExecutionPolicy Bypass -File .\update-cookies.ps1
#
# It exports the cookies with yt-dlp, keeps only YouTube and Google ones, uploads them
# to the project's private Vercel Blob store, and deletes the local copy.
# The site picks them up within about 2 minutes.

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$blobPath = 'secrets/yt-cookies.txt'
$testVideo = 'https://youtu.be/jNQXAC9IVRw'
$raw = Join-Path $env:TEMP ("yt-cookies-" + [guid]::NewGuid().ToString('N') + '.txt')
$clean = "$raw.clean"

function Get-BlobToken {
    if (-not (Test-Path '.env.local')) { return $null }
    $line = Get-Content '.env.local' | Where-Object { $_ -like 'BLOB_READ_WRITE_TOKEN=*' } | Select-Object -First 1
    if (-not $line) { return $null }
    return $line.Substring('BLOB_READ_WRITE_TOKEN='.Length).Trim().Trim('"')
}

try {
    if (-not (Get-Command yt-dlp -ErrorAction SilentlyContinue)) { throw 'yt-dlp is not installed.' }
    if (-not (Get-Command vercel -ErrorAction SilentlyContinue)) { throw 'The Vercel CLI is not installed.' }

    Write-Host 'Exporting cookies from Firefox...'
    & yt-dlp --quiet --no-warnings --cookies-from-browser firefox --cookies $raw --skip-download $testVideo
    if (-not (Test-Path $raw)) { throw 'yt-dlp did not export any cookies. Is Firefox installed and signed in to YouTube?' }

    # Keep only YouTube and Google cookies; drop every other site's.
    $keep = Get-Content $raw | Where-Object {
        $fields = $_ -split "`t"
        $fields.Count -eq 7 -and ($fields[0] -match '(^|\.)(youtube\.com|google\.com)$')
    }
    if (-not ($keep | Where-Object { $_ -match "`t(SID|__Secure-3PSID|LOGIN_INFO)`t" })) {
        throw 'No YouTube sign-in cookies found. Sign in to YouTube in Firefox and try again.'
    }
    $lines = @('# Netscape HTTP Cookie File') + $keep
    [IO.File]::WriteAllText($clean, ($lines -join "`n") + "`n", (New-Object Text.UTF8Encoding($false)))

    $token = Get-BlobToken
    if (-not $token) {
        Write-Host 'Getting the project settings from Vercel...'
        & vercel env pull .env.local --environment development --yes | Out-Null
        $token = Get-BlobToken
    }
    if (-not $token) { throw 'No BLOB_READ_WRITE_TOKEN found. Run "vercel link" in this folder first.' }

    Write-Host "Uploading $($keep.Count) cookies to the private Blob store..."
    & vercel blob put $clean --pathname $blobPath --access private --force --no-multipart --rw-token $token | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Uploading to Vercel Blob failed.' }

    Write-Host 'Done. The site will use the new cookies within about 2 minutes.' -ForegroundColor Green
}
catch {
    Write-Host "Failed: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
finally {
    Remove-Item -LiteralPath $raw, $clean -Force -ErrorAction SilentlyContinue
}
