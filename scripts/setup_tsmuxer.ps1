<#
.SYNOPSIS
Sets up tsmuxer_rebuild.py on Windows.

.DESCRIPTION
Downloads the tsMuxeR versions with different output from their GitHub
releases, checks them and creates rebuild.cmd in the folder:

  C:\tsmuxer\rebuild.cmd sample.srs disc.iso -o output

Needs Python 3. Run it again to add versions or to repair the folder: versions
that are there already are not downloaded again.

.PARAMETER Folder
Where to put the tsMuxeR versions and rebuild.cmd.

.PARAMETER Fork
Also get these releases of https://github.com/teaching-droid/tsMuxer, where
the development continued after 2.7.0. Only useful for releases after v4.0.0:
the earlier ones with different output are always included.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File scripts\setup_tsmuxer.ps1

.EXAMPLE
powershell -ExecutionPolicy Bypass -File scripts\setup_tsmuxer.ps1 -Folder D:\tsmuxer -Fork latest
#>
param(
	[string]$Folder = "C:\tsmuxer",
	[string]$Fork = ""
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"  # the progress bar is very slow
[Net.ServicePointManager]::SecurityProtocol =
	[Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
Add-Type -AssemblyName System.IO.Compression.FileSystem

$releases = "https://github.com/justdan96/tsMuxer/releases/download"
# the names sort in the order the versions are tried
$versions = @(
	@("1-2019-12-16", "nightly-2019-12-16--01-10-10/2019-12-16--01-10-10.w64-nightly-2019-12-16--01-10-10.zip",
	  "a2532f8b72a668e3ddbfd262cea752cd0e738e97ed63551e88796b578f1f63f2"),
	@("2-2020-08-31", "nightly-2020-08-31--02-13-44/w64-nightly-2020-08-31--02-13-44.zip",
	  "13d4094d794a8f6e51d15bad1e9bcfe6b5607e3f548695fe7012d4f33f3e85d1"),
	@("3-2022-05-29", "nightly-2022-05-29-03-08-54/w64.zip",
	  "0920fa012fcbcb736658fd8904baaef1c52a8057b9b39fa84507bceaa1755a00"),
	@("4-2022-06-29", "nightly-2022-06-29-03-21-35/w64.zip",
	  "8f674350346c5b3a0bcbcbe926ff322530737c6bbf73cbb8030ec2a29851d21c"),
	@("5-2022-11-23", "nightly-2022-11-23-02-43-45/w64.zip",
	  "6bbb5a763b61cdb9f1cd3d6f94d54b22cae9d8beed84f153d812566d1f4853c7"),
	@("6-2023-05-26", "nightly-2023-05-26-02-07-16/w64.zip",
	  "f56cd7d8ea7307cbdf11df40d9cc634e0ac51235f1118fc4830b43b1f25a16e8"),
	@("7-2023-06-19", "nightly-2023-06-19-02-18-04/w64.zip",
	  "4835ad975f5ca2cb98eb735e1c689526188986d39cf3f83140b81af0da9d24f8"),
	@("8-2.7.0", "2.7.0/tsMuxer-2.7.0-win64.zip",
	  "e3cf117d2c6f01332188123641c63fe38ab9731ae7aa23645f6f9a261a7a301c")
)
# v2.8.0 up to v2.18.16 have the same output as 2.7.0, v2.19 the same as
# v2.20.0 and v3 the same as v4.0.0
$forkReleases = "https://github.com/teaching-droid/tsMuxer/releases/download"
$forkVersions = @(
	@("9-v02.20.00", "v2.20.0/tsMuxeR-2.20.0-windows-x64.zip",
	  "1ef936c1fa6172abace296e878deaaca83fdea9f00256981d6d52c2fe71e7d89"),
	@("9-v04.00.00", "v4.0.0/tsMuxeR-4.0.0-windows-x64.zip",
	  "5d2ccce0a855d7d44b62cf28f35e7942e94558d6ec1cef78ce0bc7fe5ded0eb0")
)

function Find-Python {
	foreach ($command in @("py", "-3"), @("python"), @("python3")) {
		$name = $command[0]
		$options = @($command | Select-Object -Skip 1)
		if (-not (Get-Command $name -ErrorAction SilentlyContinue)) { continue }
		try {
			# without Python, python.exe can be a link to the Microsoft Store
			$path = $null | & $name @options -c "import sys; print(sys.executable if sys.version_info[0] > 2 else '')" 2>$null
		} catch { continue }
		if ($LASTEXITCODE -eq 0 -and $path) { return "$path".Trim() }
	}
	throw "Python 3 not found. Get it from https://www.python.org/downloads/ and run this script again."
}

function Install-Version($name, $url, $hash, $onlyExe) {
	$target = Join-Path $Folder $name
	if (Test-Path -LiteralPath (Join-Path $target "tsMuxeR.exe")) {
		Write-Host "$name is there already"
		return
	}
	Write-Host "$name downloading"
	$zip = Join-Path $Folder "$name.zip"
	try {
		Invoke-WebRequest $url -OutFile $zip -UseBasicParsing
		if (-not $hash) {
			Write-Warning "$name has no checksum to verify"
		} elseif ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $hash) {
			throw "$name has a wrong checksum: not installed"
		}
		New-Item -ItemType Directory -Force $target | Out-Null
		$archive = [IO.Compression.ZipFile]::OpenRead($zip)
		try {
			# later releases need the DLL files next to it
			$exe = $archive.Entries | Where-Object Name -eq "tsMuxeR.exe" | Select-Object -First 1
			if (-not $exe) { throw "$name has no tsMuxeR.exe" }
			$base = $exe.FullName.Substring(0, $exe.FullName.Length - $exe.Name.Length)
			# the exe last: it shows that the version is complete
			$files = @($archive.Entries | Where-Object {
				-not $onlyExe -and $_.Name -like "*.dll" -and $_.FullName -eq $base + $_.Name
			}) + $exe
			foreach ($file in $files) {
				[IO.Compression.ZipFileExtensions]::ExtractToFile(
					$file, (Join-Path $target $file.Name), $true)
			}
		} finally {
			$archive.Dispose()
		}
	} finally {
		Remove-Item -LiteralPath $zip -ErrorAction SilentlyContinue
	}
}

function Install-Fork($tag) {
	$api = "https://api.github.com/repos/teaching-droid/tsMuxer/releases/"
	if ($tag -eq "latest") { $api += "latest" } else { $api += "tags/$tag" }
	$release = Invoke-RestMethod $api -UseBasicParsing
	$asset = $release.assets | Where-Object name -match '^(w64|tsMuxeR-[\d.]+-windows-x64)\.zip$' |
		Select-Object -First 1
	if (-not $asset) { throw "$tag has no download for Windows" }
	$numbers = $release.tag_name.TrimStart("v").Split(".") | ForEach-Object { "{0:00}" -f [int]$_ }
	$hash = "$($asset.digest)" -replace "^sha256:", ""
	Install-Version ("9-v" + ($numbers -join ".")) $asset.browser_download_url $hash $false
}

if (-not [Environment]::Is64BitOperatingSystem) { throw "64-bit Windows is needed" }
$script = Join-Path $PSScriptRoot "tsmuxer_rebuild.py"
if (-not (Test-Path -LiteralPath $script)) {
	throw "tsmuxer_rebuild.py not found: keep this script in the scripts folder of pyrescene"
}
$python = Find-Python
Write-Host "Python: $python"
New-Item -ItemType Directory -Force $Folder | Out-Null
$Folder = (Resolve-Path -LiteralPath $Folder).ProviderPath

$failed = @()
foreach ($version in $versions) {
	try {
		Install-Version $version[0] "$releases/$($version[1])" $version[2] $true
	} catch {
		Write-Warning "$($version[0]): $($_.Exception.Message)"
		$failed += $version[0]
	}
}
foreach ($version in $forkVersions) {
	try {
		Install-Version $version[0] "$forkReleases/$($version[1])" $version[2] $false
	} catch {
		Write-Warning "$($version[0]): $($_.Exception.Message)"
		$failed += $version[0]
	}
}
foreach ($tag in $Fork.Split(",") | ForEach-Object Trim | Where-Object { $_ }) {
	try {
		Install-Fork $tag
	} catch {
		Write-Warning "${tag}: $($_.Exception.Message)"
		$failed += $tag
	}
}

# %~dp0 ends with a backslash: the dot keeps it from escaping the quote
$cmd = Join-Path $Folder "rebuild.cmd"
$lines = "@echo off", "chcp 65001 > nul",
	"`"$python`" -W ignore `"$script`" -t `"%~dp0.`" %*"
[IO.File]::WriteAllLines($cmd, $lines, (New-Object Text.UTF8Encoding $false))

& $cmd --help > $null
if ($LASTEXITCODE) { throw "tsmuxer_rebuild.py does not start" }
if ($failed) {
	Write-Warning "Not installed: $($failed -join ', '). Run this script again to retry."
}
Write-Host ""
Write-Host "Ready. To rebuild a sample:"
Write-Host "  $cmd sample.srs disc.iso -o output"
if ($failed) { exit 1 }
