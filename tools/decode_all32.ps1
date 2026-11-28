# Decode all MMF frames with the vendor decoder, write PCM to disk.
$ErrorActionPreference = 'Stop'

$dll   = 'C:\Program Files (x86)\Mi Smart Mouse\asc_lib.dll'
$inBin = 'C:\Temp\full.bin'
$outPcm = 'C:\Temp\out.pcm'
$pktLen = 40
$samples = 320
$mode = 1

$src = @'
using System;
using System.Runtime.InteropServices;
public class AscAll {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern IntPtr LoadLibraryW(string p);
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern IntPtr GetProcAddress(IntPtr h, string n);
    public delegate short DecInitDel(short mode);
    public delegate short DecDel(IntPtr buf, IntPtr outBuf, int samples, short mode);
}
'@
Add-Type -TypeDefinition $src

$h = [AscAll]::LoadLibraryW($dll)
$pInit = [AscAll]::GetProcAddress($h, 'ASC_Decoder_Init')
$pDec  = [AscAll]::GetProcAddress($h, 'ASC_Decoder')
$dInit = [Runtime.InteropServices.Marshal]::GetDelegateForFunctionPointer($pInit, [AscAll+DecInitDel])
$dDec  = [Runtime.InteropServices.Marshal]::GetDelegateForFunctionPointer($pDec,  [AscAll+DecDel])

$r0 = $dInit.Invoke([int16]$mode)
Write-Output ("Init(" + $mode + ") = " + $r0)

$all = [IO.File]::ReadAllBytes($inBin)
$nPkt = [int]([math]::Floor($all.Length / $pktLen))
Write-Output ("input " + $all.Length + " bytes = " + $nPkt + " packets")

$inPtr  = [Runtime.InteropServices.Marshal]::AllocHGlobal($pktLen)
$outPtr = [Runtime.InteropServices.Marshal]::AllocHGlobal(8192)
$ms = New-Object System.IO.MemoryStream
$okCount = 0
$tmp = New-Object byte[] 1280

for ($i = 0; $i -lt $nPkt; $i++) {
    [Array]::Copy($all, $i * $pktLen, $tmp, 0, $pktLen)
    [Runtime.InteropServices.Marshal]::Copy($tmp, 0, $inPtr, $pktLen)
    $r = $dDec.Invoke($inPtr, $outPtr, $samples, [int16]$mode)
    if ($r -gt 0) {
        $okCount++
        $bytes = $r * 2
        $buf = New-Object byte[] $bytes
        [Runtime.InteropServices.Marshal]::Copy($outPtr, $buf, 0, $bytes)
        $ms.Write($buf, 0, $bytes)
    }
}

[IO.File]::WriteAllBytes($outPcm, $ms.ToArray())
Write-Output ("decoded packets: " + $okCount + " / " + $nPkt)
Write-Output ("pcm bytes: " + $ms.Length + "  duration@16k: " + [math]::Round($ms.Length / 2 / 16000, 2) + "s")

# quick amplitude check
$data = [IO.File]::ReadAllBytes($outPcm)
$maxVal = 0
$sumSq = 0.0
$cnt = [int]($data.Length / 2)
for ($i = 0; $i -lt $cnt; $i++) {
    $v = [BitConverter]::ToInt16($data, $i * 2)
    $a = [math]::Abs($v)
    if ($a -gt $maxVal) { $maxVal = $a }
    $sumSq += [double]$v * [double]$v
}
$rms = [math]::Sqrt($sumSq / [math]::Max($cnt, 1))
Write-Output ("peak=" + $maxVal + "  rms=" + [math]::Round($rms, 2))

[Runtime.InteropServices.Marshal]::FreeHGlobal($inPtr)
[Runtime.InteropServices.Marshal]::FreeHGlobal($outPtr)
Write-Output "DONE"
