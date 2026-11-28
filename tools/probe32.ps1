# Load asc_lib.dll (PE32/x86) inside 32-bit PowerShell.
$ErrorActionPreference = 'Stop'

$dll = 'C:\Program Files (x86)\Mi Smart Mouse\asc_lib.dll'
Write-Output ("Is64BitProcess=" + [Environment]::Is64BitProcess + " (False means 32-bit)")

$src = @'
using System;
using System.Runtime.InteropServices;
public class Asc {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern IntPtr LoadLibraryW(string path);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern IntPtr GetProcAddress(IntPtr h, string name);
    [DllImport("kernel32.dll")]
    public static extern bool FreeLibrary(IntPtr h);
}
'@

try {
    Add-Type -TypeDefinition $src -ErrorAction Stop
    Write-Output "Add-Type OK"
} catch {
    Write-Output ("Add-Type FAILED: " + $_.Exception.Message)
    exit 1
}

$h = [Asc]::LoadLibraryW($dll)
if ($h -eq [IntPtr]::Zero) {
    $err = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
    Write-Output ("LoadLibrary FAILED err=" + $err)
    exit 1
}
Write-Output ("DLL loaded, handle=0x" + $h.ToString("X"))

$names = @('ASC_Decoder_Init','ASC_Decoder','ASC_Set_Parameter','ASC_Set_VAD_Parameter','mmf_decrypt','Output_Decoder_PCM_File')
foreach ($fn in $names) {
    $p = [Asc]::GetProcAddress($h, $fn)
    if ($p -eq [IntPtr]::Zero) {
        Write-Output ("  " + $fn.PadRight(24) + " NOT FOUND")
    } else {
        Write-Output ("  " + $fn.PadRight(24) + " 0x" + $p.ToString("X"))
    }
}

[void][Asc]::FreeLibrary($h)
Write-Output "DONE"
