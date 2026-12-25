#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Regression tests for Android eBPF hardening & linux-5.15.y security/bugfix backports."""
import argparse
from pathlib import Path
import resource
import subprocess
import tempfile
from test_jmp32 import ROOT, function


def macro(text, name):
    lines = text[text.index('#define ' + name + '('):].splitlines(True)
    out = ''
    for line in lines:
        out += line
        if not line.rstrip().endswith('\\'):
            return out
    raise AssertionError(name)


def check_static_invariants():
    defconfig = (ROOT / 'arch/arm64/configs/vendor/xiaomi/miatoll_defconfig').read_text()
    assert 'CONFIG_BPF_SYSCALL=y' in defconfig
    assert 'CONFIG_CGROUP_BPF=y' in defconfig
    assert 'CONFIG_BPF_JIT=y' in defconfig
    assert 'CONFIG_BPF_JIT_ALWAYS_ON=y' in defconfig
    assert 'CONFIG_BPF_UNPRIV_DEFAULT_OFF=y' not in defconfig

    selinux = (ROOT / 'security/selinux/hooks.c').read_text()
    for sym in ('selinux_bpf(', 'selinux_bpf_map(', 'selinux_bpf_prog('):
        assert sym in selinux, sym

    ringbuf = (ROOT / 'kernel/bpf/ringbuf.c').read_text()
    assert 'irq_work_sync(&rb->work);' in ringbuf
    assert ringbuf.index('irq_work_sync(&rb->work);') < ringbuf.index('vunmap(rb);')
    assert 'while (prod_pos - pend_pos > 0)' in ringbuf

    qstack = (ROOT / 'kernel/bpf/queue_stack_maps.c').read_text()
    assert 'attr->max_entries >= U32_MAX / attr->value_size' in qstack

    cgroup = (ROOT / 'kernel/bpf/cgroup.c').read_text()
    assert 'kvfree(*buf);' in cgroup
    assert 'if (ctx.optlen < 0)' in cgroup
    assert "((char *)ctx->new_val)[buf_len] = '\\0';" in cgroup

    verifier = (ROOT / 'kernel/bpf/verifier.c').read_text()
    assert 'static int check_stack_slot_within_bounds(s64 off,' in verifier
    assert 's64 min_off, max_off;' in verifier
    assert 'if (dst_reg != ptr_reg)\n\t\t*dst_reg = *ptr_reg;' in verifier
    assert 'if (subprogno == 0)' in verifier
    assert 'if (env->cur_state->curframe)' in verifier
    assert 'smp_load_acquire(&btf_vmlinux)' in verifier
    assert 'smp_store_release(&btf_vmlinux, btf)' in verifier

    btf = (ROOT / 'kernel/bpf/btf.c').read_text()
    assert '#define BTF_SHOW_MAX_DEPTH\t32' in btf
    assert 'if (show->state.depth >= BTF_SHOW_MAX_DEPTH)' in btf
    assert 'if (btf->start_id + btf->types_size >= BTF_MAX_TYPE)' in btf
    assert 'if (!btf_type_ops(t))' in btf
    assert 'if (btf->resolved_ids)' in btf
    assert 'err = btf_add_type(env, t);' in btf
    assert 'if (!btf_type_is_struct(t) || !t->size)' in btf

    htab = (ROOT / 'kernel/bpf/hashtab.c').read_text()
    assert 'if (use_raw_lock)\n\t\tpreempt_disable();' in htab
    assert 'min_t(u32, HASHTAB_MAP_LOCK_MASK, htab->n_buckets - 1)' in htab
    assert '#define HTAB_BATCH_EMPTY_RESCHED 64' in htab
    assert 'cond_resched_tasks_rcu_qs();' in htab
    assert 'hlist_nulls_for_each_entry_safe(' in htab

    netns = (ROOT / 'kernel/bpf/net_namespace.c').read_text()
    assert netns.index('mutex_lock(&netns_bpf_mutex);') < netns.index('if (old_prog && old_prog != link->prog)')

    offload = (ROOT / 'kernel/bpf/offload.c').read_text()
    assert 'maybe_get_net(dev_net(aux->offload->netdev))' in offload
    assert 'maybe_get_net(dev_net(args->offmap->netdev))' in offload

    core = (ROOT / 'kernel/bpf/core.c').read_text()
    assert 'array->aux->owner.expected_attach_type == fp->expected_attach_type' in core

    lsm = (ROOT / 'kernel/bpf/bpf_lsm.c').read_text()
    assert '.is_valid_access\t= bpf_tracing_btf_ctx_access,' in lsm


def build_c_source(mutation=None):
    jit = (ROOT / 'arch/arm64/net/bpf_jit_comp.c').read_text()
    arraymap = (ROOT / 'kernel/bpf/arraymap.c').read_text()
    bpf_h = (ROOT / 'include/linux/bpf.h').read_text()

    check_imm_macro = macro(jit, 'check_imm')
    elem_ptr_fn = function(arraymap, 'static void *array_map_elem_ptr(')
    tracing_ctx_fn = function(bpf_h, 'static inline bool bpf_tracing_ctx_access(')

    if mutation == 'check-imm-ub':
        check_imm_macro = check_imm_macro.replace('(bits) - 1', '(bits)')
    elif mutation == 'array-elem-overflow':
        elem_ptr_fn = elem_ptr_fn.replace('(u64)array->elem_size * index', 'array->elem_size * index')
    elif mutation == 'tracing-oob-off':
        tracing_ctx_fn = tracing_ctx_fn.replace('off >= sizeof(__u64)', 'off > sizeof(__u64)')
    elif mutation == 'tracing-write':
        tracing_ctx_fn = tracing_ctx_fn.replace('if (type != BPF_READ)\n\t\treturn false;', '')

    return f'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <linux/bpf.h>

typedef uint32_t u32;
typedef uint64_t u64;
typedef int64_t s64;
typedef int32_t s32;

#define MAX_BPF_FUNC_ARGS 12
#define pr_info(...) ((void)0)
enum bpf_access_type {{
    BPF_READ = 1,
    BPF_WRITE = 2,
}};

struct bpf_map {{ u32 max_entries; }};
struct bpf_array {{
    struct bpf_map map;
    u32 elem_size;
    u32 index_mask;
    char *value;
}};

{check_imm_macro}

static int run_check_imm(int bits, s64 imm)
{{
    int i = 0;
    (void)i;
    check_imm(bits, imm);
    return 0;
}}

{elem_ptr_fn}

{tracing_ctx_fn}

int main(void)
{{
    /* check_imm bounds + no UBSan shift-exponent / signed-shift UB */
    assert(run_check_imm(19, (1LL << 18) - 1) == 0);
    assert(run_check_imm(19, -(1LL << 18)) == 0);
    assert(run_check_imm(19, (1LL << 18)) == -EINVAL);
    assert(run_check_imm(19, -(1LL << 18) - 1) == -EINVAL);
    assert(run_check_imm(26, (1LL << 25) - 1) == 0);
    assert(run_check_imm(26, -(1LL << 25)) == 0);
    assert(run_check_imm(26, (1LL << 25)) == -EINVAL);
    assert(run_check_imm(32, (1LL << 31) - 1) == 0);
    assert(run_check_imm(32, -(1LL << 31)) == 0);
    assert(run_check_imm(32, (1LL << 31)) == -EINVAL);
    assert(run_check_imm(32, -(1LL << 31) - 1) == -EINVAL);

    /* array_map_elem_ptr 64-bit product (0x10000 * 0x10001 != 0x10000) */
    char base_buf[16] = {{0}};
    struct bpf_array arr = {{
        .map = {{ .max_entries = 0x20000 }},
        .elem_size = 0x10000U,
        .index_mask = 0x1ffffU,
        .value = base_buf,
    }};
    uintptr_t p = (uintptr_t)array_map_elem_ptr(&arr, 0x10001U);
    assert((u64)(p - (uintptr_t)base_buf) == 0x100010000ULL);

    /* bpf_tracing_ctx_access offset, type, and alignment checks */
    assert(!bpf_tracing_ctx_access(-8, 8, BPF_READ));
    assert(!bpf_tracing_ctx_access(sizeof(__u64) * MAX_BPF_FUNC_ARGS, 8, BPF_READ));
    assert(!bpf_tracing_ctx_access(0, 8, BPF_WRITE));
    assert(!bpf_tracing_ctx_access(4, 8, BPF_READ));
    assert(bpf_tracing_ctx_access(0, 8, BPF_READ));
    assert(bpf_tracing_ctx_access(8 * (MAX_BPF_FUNC_ARGS - 1), 8, BPF_READ));

    puts("PASS: 5.15.y hardening invariants, check_imm, array_map_elem_ptr, bpf_tracing_ctx_access");
    return 0;
}}
'''


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--cc', default='cc')
    a = p.parse_args()
    check_static_invariants()
    with tempfile.TemporaryDirectory(prefix='bpf-hardening-515-') as tmp:
        c, binary = Path(tmp) / 'test.c', Path(tmp) / 'test'
        uapi = Path(tmp) / 'uapi/linux'
        uapi.mkdir(parents=True)
        for name in ('bpf.h', 'bpf_common.h'):
            (uapi / name).write_text((ROOT / 'include/uapi/linux' / name).read_text())
        for mutation in (None, 'check-imm-ub', 'array-elem-overflow',
                         'tracing-oob-off', 'tracing-write'):
            c.write_text(build_c_source(mutation))
            subprocess.run([a.cc, '-std=gnu11', '-O1', '-g', '-Wall', '-Wextra',
                            '-Werror', '-Wno-unused-parameter', '-Wno-sign-compare',
                            '-fsanitize=undefined', '-fno-sanitize-recover=all',
                            '-I' + str(uapi.parent), str(c), '-o', str(binary)],
                           check=True)
            res = subprocess.run([str(binary)], capture_output=True, text=True,
                                 preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)))
            if (res.returncode == 0) != (mutation is None):
                raise AssertionError(f'{mutation}: {res.stdout}\n{res.stderr}')
            print(f'{mutation or "fixed source"}: ' + ('rejected as expected' if mutation else res.stdout.strip()))


if __name__ == '__main__':
    main()
