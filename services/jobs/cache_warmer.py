"""Cache warm-up job (fault workload): holds a fixed amount of resident memory."""
import sys
import time

mb = int(sys.argv[1])
blocks = []
for _ in range(mb // 8):
    b = bytearray(8 * 2**20)
    for i in range(0, len(b), 4096):
        b[i] = 1
    blocks.append(b)
while True:
    time.sleep(1)
