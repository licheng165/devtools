#!/usr/bin/env python3
"""Single-host, one-TP-group smoke test for MemFabric Hybrid 1.3.1 on Ascend A2.

Run in a fresh job with no competing MemFabric shared pools in this IPC namespace.
torchrun --standalone --nproc-per-node=2 test_mf_a2_offload.py --port 18650
The owner backs one GiB of shared DRAM. Gloo transports only control messages.
"""
import argparse
import ctypes
from datetime import timedelta
import os
from pathlib import Path


def layout():
    # Exercise the small-list and KV branches, including an odd tail, a skipped
    # destination, non-32-byte multiples and an entry larger than an 88 KiB slot.
    return ([512, 64], [512] * 23 + [128 * 1024] + [64] * 21 + [0, 97, 128] + [257])


def positions(lengths):
    offsets = []
    cursor = 32
    for length in lengths:
        offsets.append(cursor)
        cursor += ((length + 31) // 32 + 1) * 32
    return offsets, (cursor + 4095) // 4096 * 4096


def expected(torch, rank, lengths, offsets, stride, phase):
    # Keep guard bytes between entries. A missing transfer or an overrun must fail.
    data = torch.full((stride,), 0xA5, dtype=torch.uint8)
    for i, (off, count) in enumerate(zip(offsets, lengths)):
        data[off:off + count] = ((torch.arange(count) + i * 23 + rank * 41 + phase * 71) % 251).to(torch.uint8)
    return data


def check_all(torch, dist, ok, stage):
    flag = torch.tensor([int(ok)], dtype=torch.int32)
    dist.all_reduce(flag, op=dist.ReduceOp.MIN)
    if not flag.item():
        raise RuntimeError(f"rank {dist.get_rank()} {stage} failed on at least one rank (local={ok})")


def copy(torch, offload, src, dst, lengths, device):
    # The launch is asynchronous. Retain the pointer arrays until synchronization.
    srcs = torch.tensor(src, dtype=torch.int64, device=device)
    dsts = torch.tensor(dst, dtype=torch.int64, device=device)
    sizes = torch.tensor(lengths, dtype=torch.int32, device=device)
    count = torch.tensor(len(lengths), dtype=torch.int32, device=device)
    ret = offload.sparse_copy(srcs, dsts, sizes, count, device)
    torch.npu.synchronize()
    if ret != 0:
        raise RuntimeError(f"sparse_copy returned {ret}")


def exercise(torch, dist, offload, device):
    rank, world = dist.get_rank(), dist.get_world_size()
    capacity = max(positions(lengths)[1] for lengths in layout()) * world
    owner = offload.empty([capacity], dtype=torch.uint8) if rank == 0 else None
    base = torch.tensor([owner.data_ptr() if rank == 0 else 0], dtype=torch.int64)
    dist.broadcast(base, src=0)
    for lengths in layout():
        offsets, stride = positions(lengths)
        hva = base.item() + rank * stride
        # Never send the leader's DVA to the followers. Each calls the local HAL mapping.
        dva = offload.get_dva(hva)
        ptrs = [offload.get_dva(hva + off) for off in offsets]
        valid = (bool(dva) and all(ptr == dva + off for ptr, off in zip(ptrs, offsets))
                 and offload.get_dva(hva + stride - 1) == dva + stride - 1)
        check_all(torch, dist, valid, "local DVA mapping")
        if owner is not None:
            owner.fill_(0xA5)
        dist.barrier()
        data = expected(torch, rank, lengths, offsets, stride, 0).to(device)
        hbm = [data.data_ptr() + off for off in offsets]
        copy(torch, offload, hbm, ptrs, lengths, device)
        dist.barrier()
        good = True
        if owner is not None:
            for peer in range(world):
                span = owner[peer * stride:(peer + 1) * stride]
                good &= torch.equal(span, expected(torch, peer, lengths, offsets, stride, 0))
                span.copy_(expected(torch, peer, lengths, offsets, stride, 1))
        check_all(torch, dist, good, "NPU to owner DRAM including guard bytes")
        data.fill_(0xA5)
        copy(torch, offload, ptrs, hbm, lengths, device)
        good = torch.equal(data.cpu(), expected(torch, rank, lengths, offsets, stride, 1))
        check_all(torch, dist, good, "owner DRAM to NPU including guard bytes")
        print(f"rank={rank} entries={len(lengths)} local_dva_equals_hva={dva == hva} D2H+H2D OK", flush=True)
    dist.barrier()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18650, help="free MemFabric store port, different from MASTER_PORT")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535 or args.port == int(os.getenv("MASTER_PORT", "-1")):
        parser.error("choose an unused MemFabric store port in 1024..65535 different from MASTER_PORT")
    world = int(os.getenv("WORLD_SIZE", "0"))
    if world != int(os.getenv("LOCAL_WORLD_SIZE", "-1")) or not 2 <= world <= 8:
        parser.error("use single-node torchrun with 2 to 8 visible A2 devices, one process per device")
    import torch
    import torch.distributed as dist
    import torch_npu  # noqa: F401
    import memfabric_hybrid as mf
    from memfabric_hybrid import offload

    idx = int(os.environ["LOCAL_RANK"])
    torch.npu.set_device(idx)
    device = torch.device("npu", idx)
    kernel = Path(mf.get_lib_path()) / "libmf_hybm_accoffload.so"
    if not kernel.is_file() or not kernel.stat().st_size:
        raise RuntimeError(f"Missing or empty kernel {kernel}. Use a writable wheel environment and install A2 kernels")
    library = ctypes.CDLL(str(kernel))
    getattr(library, "AccOffloadSparseCopy")
    dist.init_process_group("gloo", timeout=timedelta(seconds=240))
    active = False
    try:
        rank = dist.get_rank()
        if rank == 0:
            print(f"MemFabric={mf.__file__} kernel={kernel} chip={torch.npu.get_device_name(idx)}", flush=True)
        cfg = offload.OffloadConfig()
        cfg.scene = offload.Scene.SHARED
        cfg.world_size = cfg.local_world_size = world
        cfg.rank_id, cfg.device_id = rank, idx
        cfg.reserve_size = 1 << 30
        cfg.alloc_size = cfg.reserve_size if rank == 0 else 0
        cfg.store_url = f"tcp://127.0.0.1:{args.port}"
        status = offload.initialize(cfg)
        active = status == 0
        check_all(torch, dist, active, f"offload.initialize returned {status}")
        exercise(torch, dist, offload, device)
    finally:
        if active:
            offload.uninitialize()
        dist.destroy_process_group()
    if rank == 0:
        print(f"PASS SHARED sparse_copy on {world} ranks", flush=True)


if __name__ == "__main__":
    main()
