"""Batch report job (fault workload): CPU-bound worker processes."""
import multiprocessing as mp
import sys


def work(_):
    x = 1
    while True:
        x = (x * 1103515245 + 12345) % 2147483648


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 4
    ps = [mp.Process(target=work, args=(i,)) for i in range(n)]
    for p in ps:
        p.start()
    for p in ps:
        p.join()
