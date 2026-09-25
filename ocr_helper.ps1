<#
.SYNOPSIS
  OCR helper for the opal scanned-document ingest path.

.DESCRIPTION
  Turns one scanned PDF or image file into text using Windows Runtime APIs
  that ship with Windows 11 (no install, no network):

    * Windows.Data.Pdf          rasterizes PDF pages to bitmaps.
    * Windows.Media.Ocr         recognizes text on a bitmap.

  opal's Python layer (ingestion/ocr.py) calls this with:

    powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass \
        -File ocr_helper.ps1 -Probe -OutJson probe.json        # capability check
    powershell ... -File ocr_helper.ps1 -Path file.pdf -OutJson out.json

  The result is always written as UTF-8 JSON to -OutJson:
    Probe:   { ok, engine, languages[], pdf_supported, error }
    Extract: { ok, engine, pages:[{n,text}], warnings[], error }

  Requires Windows PowerShell 5.1 (WinRT projection; PowerShell 7 on .NET
  cannot load these Windows.* types the same way).

  Diagnostics: set $env:OPAL_OCR_TRACE=1 to print each async await and the
  fatal error with its stack to the console (JSON result is unaffected).
#>
[CmdletBinding()]
param(
    [switch]$Probe,
    [string]$Path = "",
    [string]$OutJson = ""
)

$ErrorActionPreference = "Stop"

function Write-ResultJson {
    param($Result)
    if (-not $OutJson) { return }
    $json = $Result | ConvertTo-Json -Compress -Depth 8
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($OutJson, $json, $utf8NoBom)
}

function Fail {
    param([string]$Message)
    Write-ResultJson @{ ok = $false; engine = "win"; error = $Message }
    exit 1
}

function Trace {
    param([string]$Message)
    if ($env:OPAL_OCR_TRACE) {
        Write-Host ("[ocr.trace] " + $Message)
    }
}

# ---------------------------------------------------------------------------
# WinRT async bridge (PowerShell 5.1)
# ---------------------------------------------------------------------------

try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
} catch {
    Fail "System.Runtime.WindowsRuntime is unavailable: $($_.Exception.Message)"
}

$script:ocrTypesLoaded = $false
$script:pdfTypesLoaded = $false
$script:loadErrors = @()

# Activate the WinRT contracts we use. Each is written as a full type literal
# (the documented WinRT-from-PowerShell-5.1 form, with the ContentType part) so
# the projection actually loads; a bare [Windows.*] name later only resolves
# once its contract is activated here. These core contracts ship with Windows
# 11, so a failure here should be rare -- and when it happens the helper
# reports unavailable rather than crashing. PDF (Windows.Data.Pdf) is loaded in
# its own block so a missing PDF contract cannot disable image OCR.
try {
    $null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
    $null = [Windows.Storage.FileAccessMode, Windows.Storage, ContentType=WindowsRuntime]
    $null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
    $null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType=WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrResult, Windows.Media.Ocr, ContentType=WindowsRuntime]
    $null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
    $script:ocrTypesLoaded = $true
} catch {
    $script:loadErrors += $_.Exception.Message
}

if ($script:ocrTypesLoaded) {
    try {
        $null = [Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType=WindowsRuntime]
        $null = [Windows.Data.Pdf.PdfPage, Windows.Data.Pdf, ContentType=WindowsRuntime]
        $null = [Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType=WindowsRuntime]
        $script:pdfTypesLoaded = $true
    } catch {
        $script:loadErrors += $_.Exception.Message
    }
}

# AsTask(IAsyncOperation<T>) -> Task<T>
$script:asTaskGeneric = $null
$script:asTaskAction = $null
$winrtMethods = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq "AsTask" -and $_.GetParameters().Count -eq 1
}
foreach ($m in $winrtMethods) {
    $p = $m.GetParameters()[0].ParameterType
    if ($p.IsGenericType -and $p.GetGenericTypeDefinition().Name -eq 'IAsyncOperation`1') {
        $script:asTaskGeneric = $m
    } elseif ($p.Name -eq "IAsyncAction") {
        $script:asTaskAction = $m
    }
}

function Await-Op {
    param($Operation, [Type]$ResultType)
    if ($null -eq $script:asTaskGeneric) {
        throw "No AsTask(IAsyncOperation<T>) overload found"
    }
    Trace ("Await-Op -> " + $ResultType.FullName + " (op=" + $Operation.GetType().FullName + ")")
    $asTask = $script:asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($Operation))
    Trace ("  AsTask.Invoke ok, task=" + $netTask.GetType().FullName)
    try {
        $netTask.Wait(-1) | Out-Null
    } catch [System.AggregateException] {
        throw $_.Exception.InnerException
    }
    try {
        return $netTask.Result
    } catch [System.AggregateException] {
        throw $_.Exception.InnerException
    }
}

function Await-Action {
    param($Operation)
    if ($null -eq $script:asTaskAction) {
        throw "No AsTask(IAsyncAction) overload found"
    }
    Trace ("Await-Action (op=" + $Operation.GetType().FullName + ")")
    $netTask = $script:asTaskAction.Invoke($null, @($Operation))
    Trace ("  AsTaskAction.Invoke ok, task=" + $netTask.GetType().FullName)
    try {
        $netTask.Wait(-1) | Out-Null
    } catch [System.AggregateException] {
        throw $_.Exception.InnerException
    }
}

# ---------------------------------------------------------------------------
# Capability probe
# ---------------------------------------------------------------------------

function Invoke-Probe {
    $languages = @()
    $pdfOk = $false
    $errorText = $null
    try {
        if ($script:ocrTypesLoaded) {
            $languages = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages) |
                ForEach-Object { $_.LanguageTag }
        }
    } catch {
        $errorText = $_.Exception.Message
    }
    $pdfOk = $script:pdfTypesLoaded
    Write-ResultJson @{
        ok            = ($languages.Count -gt 0)
        engine        = "win"
        languages     = @($languages)
        pdf_supported = $pdfOk
        error         = $errorText
    }
    if ($languages.Count -gt 0) { exit 0 } else { exit 2 }
}

# ---------------------------------------------------------------------------
# OCR primitives
# ---------------------------------------------------------------------------

function Get-OcrEngine {
    # Prefer an English recognizer when several languages are installed.
    try {
        $available = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages)
        foreach ($lang in $available) {
            if ($lang.LanguageTag -match '^en') {
                $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
                if ($null -ne $engine) { return $engine }
            }
        }
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        if ($null -ne $engine) { return $engine }
    } catch {
        # fall through
    }
    return $null
}

function Ocr-Bitmap {
    param([object]$SoftwareBitmap)
    $engine = Get-OcrEngine
    if ($null -eq $engine) {
        throw "Windows OCR has no recognizer language installed"
    }
    $result = Await-Op ($engine.RecognizeAsync($SoftwareBitmap)) ([Windows.Media.Ocr.OcrResult])
    $lines = @()
    foreach ($line in $result.Lines) {
        $lines += $line.Text
    }
    return ($lines -join "`n")
}

function Decode-And-Ocr {
    param([object]$Stream, [int]$PageNumber)
    $decoder = Await-Op ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($Stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await-Op (
        $decoder.GetSoftwareBitmapAsync(
            [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
            [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied
        )
    ) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $text = Ocr-Bitmap $bitmap
    return $text
}

# ---------------------------------------------------------------------------
# Extract
# ---------------------------------------------------------------------------

function Invoke-Extract {
    param([string]$FilePath)
    if (-not $script:ocrTypesLoaded) {
        Fail "Windows OCR types are unavailable: $($script:loadErrors -join '; ')"
    }
    $ext = ([System.IO.Path]::GetExtension($FilePath)).ToLowerInvariant()
    $isPdf = ($ext -eq ".pdf")

    $file = Await-Op ([Windows.Storage.StorageFile]::GetFileFromPathAsync($FilePath)) ([Windows.Storage.StorageFile])
    $stream = Await-Op ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])

    $pages = New-Object System.Collections.Generic.List[object]
    $warnings = New-Object System.Collections.Generic.List[string]

    if ($isPdf) {
        if (-not $script:pdfTypesLoaded) {
            Fail "PDF rendering (Windows.Data.Pdf) is unavailable on this system"
        }
        $pdf = Await-Op ([Windows.Data.Pdf.PdfDocument]::LoadFromStreamAsync($stream)) ([Windows.Data.Pdf.PdfDocument])
        $pageCount = [int]$pdf.PageCount
        for ($i = 0; $i -lt $pageCount; $i++) {
            $page = $pdf.GetPage($i)
            $renderOptions = New-Object Windows.Data.Pdf.PdfPageRenderOptions
            # Higher destination width -> higher DPI -> better OCR on print pages.
            $renderOptions.DestinationWidth = [uint32]2200
            $mem = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
            try {
                Await-Action ($page.RenderToStreamAsync($mem, $renderOptions))
                $mem.Seek(0)
                $text = Decode-And-Ocr $mem ($i + 1)
                $pages.Add(@{ n = ($i + 1); text = $text })
                if ([string]::IsNullOrWhiteSpace($text)) {
                    $warnings.Add("Page $($i + 1) produced no text")
                }
            } finally {
                try { $page.Dispose() } catch {}
                try { $mem.Dispose() } catch {}
            }
        }
        try { $stream.Dispose() } catch {}
    } else {
        # Single image file.
        $text = Decode-And-Ocr $stream 1
        $pages.Add(@{ n = 1; text = $text })
        if ([string]::IsNullOrWhiteSpace($text)) {
            $warnings.Add("Image produced no text")
        }
        try { $stream.Dispose() } catch {}
    }

    Write-ResultJson @{
        ok       = $true
        engine   = "win"
        pages    = $pages.ToArray()
        warnings = $warnings.ToArray()
        error    = $null
    }
}

# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

try {
    if ($Probe) {
        Invoke-Probe
    } elseif ($Path) {
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
            Fail "File not found: $Path"
        }
        Invoke-Extract $Path
    } else {
        Fail "Nothing to do: pass -Probe or -Path"
    }
} catch {
    Trace ("FATAL " + $_.Exception.GetType().FullName + ": " + $_.Exception.Message)
    if ($env:OPAL_OCR_TRACE) {
        if ($_.Exception.InnerException) {
            Trace ("  inner " + $_.Exception.InnerException.GetType().FullName + ": " + $_.Exception.InnerException.Message)
        }
        Trace ("  stack: " + $_.Exception.StackTrace)
        Trace ("  psLine: " + $_.InvocationInfo.PositionMessage)
    }
    Fail "$($_.Exception.Message)"
}
