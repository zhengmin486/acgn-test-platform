"""清除 ELF 共享库的 PT_GNU_STACK 可执行位。

ctranslate2 的 manylinux wheel 里 libctranslate2.so 链接了带可执行栈标记的
汇编代码，而容器/加固内核默认拒绝 executable stack（加载时报
"cannot enable executable stack as shared object requires"）。这里只把
PT_GNU_STACK.p_flags 的 PF_X 位清掉，不动任何代码段，等价于 execstack -c。
"""

from __future__ import annotations

import glob
import struct
import sys


def clear(path: str) -> bool:
    with open(path, "r+b") as f:
        data = bytearray(f.read())
    if data[:4] != b"\x7fELF":
        return False
    is64 = data[4] == 2
    if is64:
        e_phoff = struct.unpack_from("<Q", data, 0x20)[0]
        e_phentsize = struct.unpack_from("<H", data, 0x36)[0]
        e_phnum = struct.unpack_from("<H", data, 0x38)[0]
    else:
        e_phoff = struct.unpack_from("<I", data, 0x1C)[0]
        e_phentsize = struct.unpack_from("<H", data, 0x2A)[0]
        e_phnum = struct.unpack_from("<H", data, 0x2C)[0]
    changed = False
    for i in range(e_phnum):
        off = e_phoff + i * e_phentsize
        p_type = struct.unpack_from("<I", data, off)[0]
        if p_type == 0x6474E551:  # PT_GNU_STACK
            p_flags = struct.unpack_from("<I", data, off + 4)[0]
            if p_flags & 1:
                struct.pack_into("<I", data, off + 4, p_flags & ~1)
                with open(path, "r+b") as f:
                    f.seek(0)
                    f.write(data)
                changed = True
    return changed


if __name__ == "__main__":
    for pattern in sys.argv[1:]:
        for path in glob.glob(pattern):
            print(("cleared " if clear(path) else "unchanged ") + path, flush=True)
