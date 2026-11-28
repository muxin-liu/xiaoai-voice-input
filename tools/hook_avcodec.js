// hook 官方软件的解码入口，抓取「送进解码器的那一刻」的数据。
//
// 目的：判断 BLE 音频是否只做了一层简单变换。
//   若这里收到的数据 == 我们抓到的密文  -> 没有额外解密层，问题在编码格式
//   若这里收到的数据 != 密文            -> 存在解密层，这里 dump 出的就是明文

function hexdump(ptr, len) {
    var out = [];
    var n = Math.min(len, 48);
    for (var i = 0; i < n; i++) {
        var b = ptr.add(i).readU8();
        out.push(('0' + b.toString(16)).slice(-2));
    }
    return out.join(' ');
}

var hooked = false;

function tryHook() {
    var mod = Process.findModuleByName('avcodec-58.dll');
    if (!mod) {
        return false;
    }
    var fn = mod.findExportByName('avcodec_send_packet');
    if (!fn) {
        send({ type: 'err', msg: 'avcodec_send_packet not found' });
        return false;
    }
    send({ type: 'info', msg: 'avcodec loaded at ' + mod.base + ', hooking send_packet' });

    Interceptor.attach(fn, {
        onEnter: function (args) {
            try {
                var pkt = args[1];
                if (pkt.isNull()) return;
                // AVPacket (FFmpeg 4.x, x64): buf(0) pts(8) dts(16) data(24) size(32)
                var data = pkt.add(24).readPointer();
                var size = pkt.add(32).readInt();
                if (data.isNull() || size <= 0 || size > 4096) return;
                send({ type: 'pkt', size: size, hex: hexdump(data, size) });
            } catch (e) {
                send({ type: 'err', msg: 'read pkt: ' + e });
            }
        }
    });
    hooked = true;
    return true;
}

if (!tryHook()) {
    send({ type: 'wait', msg: 'avcodec 尚未加载，等待…' });
    var timer = setInterval(function () {
        if (tryHook()) {
            clearInterval(timer);
            send({ type: 'ready' });
        }
    }, 500);
} else {
    send({ type: 'ready' });
}
