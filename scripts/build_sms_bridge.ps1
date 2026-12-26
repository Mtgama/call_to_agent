# Builds the local USB Android SMS Bridge APK on Windows PowerShell.
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
$AppDir = Join-Path $RootDir "android\sms_bridge"
$BuildDir = Join-Path $AppDir "build"

$SdkDir = if ($env:ANDROID_HOME) { $env:ANDROID_HOME }
          elseif ($env:ANDROID_SDK_ROOT) { $env:ANDROID_SDK_ROOT }
          else { Join-Path $env:LOCALAPPDATA "Android\Sdk" }

$BuildTools = Get-ChildItem (Join-Path $SdkDir "build-tools") -Directory -ErrorAction SilentlyContinue |
    Sort-Object Name | Select-Object -Last 1 -ExpandProperty FullName
$PlatformJar = Get-ChildItem (Join-Path $SdkDir "platforms\android-*\android.jar") -ErrorAction SilentlyContinue |
    Sort-Object FullName | Select-Object -Last 1 -ExpandProperty FullName

if (-not $BuildTools -or -not $PlatformJar) {
    Write-Error "Android SDK build-tools and android.jar not found under $SdkDir. Set ANDROID_HOME and retry."
}

$ClassesDir = Join-Path $BuildDir "classes"
$DexDir = Join-Path $BuildDir "dex"
$Keystore = Join-Path $BuildDir "debug.keystore"
if (Test-Path $BuildDir) { Remove-Item -Recurse -Force $BuildDir }
New-Item -ItemType Directory -Force -Path $ClassesDir, $DexDir | Out-Null

$Sources = Get-ChildItem (Join-Path $AppDir "src\com\phoneagent\smsbridge\*.java") | ForEach-Object { $_.FullName }
& javac --release 8 -classpath $PlatformJar -d $ClassesDir @Sources

$Classes = Get-ChildItem (Join-Path $ClassesDir "com\phoneagent\smsbridge\*.class") | ForEach-Object { $_.FullName }
& (Join-Path $BuildTools "d8.bat") --min-api 24 --lib $PlatformJar --output $DexDir @Classes

$UnsignedApk = Join-Path $BuildDir "unsigned.apk"
$AlignedApk = Join-Path $BuildDir "aligned.apk"
$FinalApk = Join-Path $BuildDir "sms-bridge.apk"

& (Join-Path $BuildTools "aapt2.exe") link `
    -o $UnsignedApk `
    -I $PlatformJar `
    --manifest (Join-Path $AppDir "AndroidManifest.xml") `
    --min-sdk-version 24 `
    --target-sdk-version 26

# Inject classes.dex into unsigned.apk using .NET ZipFile (no external zip binary needed)
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::Open($UnsignedApk, "Update")
try {
    [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
        $zip, (Join-Path $DexDir "classes.dex"), "classes.dex"
    ) | Out-Null
} finally {
    $zip.Dispose()
}

& (Join-Path $BuildTools "zipalign.exe") -f 4 $UnsignedApk $AlignedApk

& keytool -genkeypair -noprompt `
    -keystore $Keystore `
    -storepass android -keypass android `
    -alias androiddebugkey `
    -keyalg RSA -keysize 2048 -validity 10000 `
    -dname "CN=PhoneAgent,O=Local,C=US" | Out-Null

& (Join-Path $BuildTools "apksigner.bat") sign `
    --ks $Keystore `
    --ks-pass pass:android `
    --key-pass pass:android `
    --out $FinalApk `
    $AlignedApk

Write-Host "Built APK: $FinalApk"
Write-Host "Install with: adb install -r -g `"$FinalApk`""
