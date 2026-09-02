param(
    [string]$InputCsv = "output\kitchen_dining_chairs_list_result.csv",
    [string]$DetailOutput = "output\detail\kitchen_dining_chairs_detail_result.csv",
    [string]$NodeCache = "output\detail\review_node_cache.json",
    [string]$CurlFile = "txt\wayfair.txt",
    [string]$Proxy = "",
    [string]$ChallengeRetryWaitsMinutes = "",
    [string]$ReviewRetryWaitsMinutes = "",
    [int]$MaxProducts = 0,
    [int]$ProductsPerBatch = 10,
    [int]$SlowMoMs = 250,
    [switch]$Headless
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $PSCommandPath
$projectRoot = Split-Path -Parent $scriptDir
Set-Location $projectRoot

$envFile = Join-Path $scriptDir "run_detail_crawl.env.ps1"
if (Test-Path $envFile) {
    . $envFile
}

$pythonExe = $env:DETAIL_CRAWL_PYTHON
if (-not $pythonExe) {
    $pythonExe = "D:\Program Files\anaconda3\envs\crawler\python.exe"
}

$detailDir = Join-Path $projectRoot "output\detail"
New-Item -ItemType Directory -Force -Path $detailDir | Out-Null

$arguments = @(
    "-u",
    "run_detail_crawl.py",
    "--input", $InputCsv,
    "--detail-output", $DetailOutput,
    "--node-cache", $NodeCache,
    "--curl-file", $CurlFile,
    "--resume",
    "--max-products", "$MaxProducts",
    "--products-per-batch", "$ProductsPerBatch",
    "--batch-interval-minutes", "0",
    "--disable-notifications",
    "--slow-mo-ms", "$SlowMoMs",
    "--detail-http-timeout-seconds", "30"
)

if ($Headless) {
    $arguments += "--headless"
}

if ($env:FIRECRAWL_API_KEY) {
    $arguments += @("--firecrawl-api-key", $env:FIRECRAWL_API_KEY)
}

if ($Proxy) {
    $arguments += @("--proxy", $Proxy)
}

if ($ChallengeRetryWaitsMinutes) {
    $arguments += @("--challenge-retry-waits-minutes", $ChallengeRetryWaitsMinutes)
}

if ($ReviewRetryWaitsMinutes) {
    $arguments += @("--review-retry-waits-minutes", $ReviewRetryWaitsMinutes)
}

& $pythonExe @arguments
