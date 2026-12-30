param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectPath
)

$ErrorActionPreference = 'Stop'
$UpdateRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$TargetRoot = (Resolve-Path $ProjectPath).Path
$BackupRoot = Join-Path $TargetRoot ('.update-backups\' + (Get-Date -Format 'yyyyMMdd-HHmmss'))

$Files = @(
    'app\api\routes.py',
    'app\core\config.py',
    'app\db.py',
    'app\main.py',
    'app\models.py',
    'app\schemas\__init__.py',
    'app\services\generation.py',
    'app\services\llm\__init__.py',
    'app\services\llm\client.py',
    'tests\test_api.py'
)

if (-not (Test-Path (Join-Path $TargetRoot 'app\main.py'))) {
    throw "目标目录不是有效的 Mavoryx 项目：$TargetRoot"
}

New-Item -ItemType Directory -Force -Path $BackupRoot | Out-Null

foreach ($RelativePath in $Files) {
    $Source = Join-Path $UpdateRoot $RelativePath
    $Destination = Join-Path $TargetRoot $RelativePath

    if (-not (Test-Path $Source -PathType Leaf)) {
        throw "更新包缺少文件：$RelativePath"
    }

    $DestinationDirectory = Split-Path -Parent $Destination
    New-Item -ItemType Directory -Force -Path $DestinationDirectory | Out-Null

    if (Test-Path $Destination -PathType Leaf) {
        $BackupFile = Join-Path $BackupRoot $RelativePath
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $BackupFile) | Out-Null
        Copy-Item -LiteralPath $Destination -Destination $BackupFile -Force
    }

    Copy-Item -LiteralPath $Source -Destination $Destination -Force
    Write-Host "已更新：$RelativePath" -ForegroundColor Green
}

Write-Host ''
Write-Host "更新完成。原文件备份位置：$BackupRoot" -ForegroundColor Cyan
Write-Host '未修改 pyproject.toml、.env、.venv、uv.lock、数据库文件、node_modules 或用户素材。' -ForegroundColor Yellow
