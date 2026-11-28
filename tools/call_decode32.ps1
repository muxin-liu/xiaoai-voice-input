# Call ASC_Decoder inside 32-bit PowerShell to decode MMF frames.
$ErrorActionPreference = 'Stop'

$dll = 'C:\Program Files (x86)\Mi Smart Mouse\asc_lib.dll'
$data = 'C:\Temp\sample.bin'
$mode = 1
$pktLen = 40
$samples = 320

$src = @'
using System;
using System.Runtime.InteropServices;
public class AscCall {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern IntPtr LoadLibraryW(string p);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern IntPtr GetProcAddress(IntPtr h, string n);
    public delegate short DecInitDel(short mode);
    public delegate short DecDel(IntPtr buf, int a, int b, short mode);
}
'@
Add-Type -TypeDefinition $src

$h = [AscCall]::LoadLibraryW($dll)
Write-Output ("base=0x" + $h.ToString("X"))

$pInit = [AscCall]::GetProcAddress($h, 'ASC_Decoder_Init')
$pDec = [AscCall]::GetProcAddress($h, 'ASC_Decoder')
Write-Output ("Init=0x" + $pInit.ToString("X") + "  Dec=0x" + $pDec.ToString("X"))

$dInit = [Runtime.InteropServices.Marshal]::GetDelegateForFunctionPointer($pInit, [AscCall+DecInitDel])
$dDec = [Runtime.InteropServices.Marshal]::GetDelegateForFunctionPointer($pDec, [AscCall+DecDel])

Write-Output ("--- calling ASC_Decoder_Init(" + $mode + ") ---")
$r0 = $dInit.Invoke([int16]$mode)
Write-Output ("Init returned: " + $r0)

$all = [IO.File]::ReadAllBytes($data)
Write-Output ("data bytes: " + $all.Length)

$pkt = New-Object byte[] $pktLen
[Array]::Copy($all, 0, $pkt, 0, $pktLen)
$ptr = [Runtime.InteropServices.Marshal]::AllocHGlobal(8192)
[Runtime.InteropServices.Marshal]::Copy($pkt, 0, $ptr, $pktLen)
$outPtr = [Runtime.InteropServices.Marshal]::AllocHGlobal(8192)
Write-Output ("input[0]=0x" + $pkt[0].ToString("X2") + "  len=" + $pktLen)
Write-Output ("in=0x" + $ptr.ToString("X") + "  out=0x" + $outPtr.ToString("X"))

Write-Output "--- calling ASC_Decoder(in, out, samples, mode) ---"
$r1 = $dDec.Invoke($ptr, $outPtr, $samples, [int16]$mode)
Write-Output ("Decoder returned: " + $r1)

$out = New-Object byte[] 1280
[Runtime.InteropServices.Marshal]::Copy($outPtr, $out, 0, 1280)
$nonzero = 0
foreach ($b in $out) { if ($b -ne 0) { $nonzero++ } }
Write-Output ("output buffer nonzero: " + $nonzero + " / 1280")
Write-Output ("first 32: " + (($out[0..31] | ForEach-Object { $_.ToString("x2") }) -join ' '))

[Runtime.InteropServices.Marshal]::FreeHGlobal($ptr)
Write-Output "DONE"
