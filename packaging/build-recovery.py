#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Assemble a recovery candidate from explicit kernel, ramdisk and stock inputs.

This performs no device operations. Boot transport matching values are private
inputs established for the target bootloader, separate from board wiring.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(4194304), b''):
            h.update(block)
    return h.hexdigest()


def run(*args):
    return subprocess.check_output([str(x) for x in args])


def configure_mix_wlan(board, baseline, mode, address_file):
    node = '/soc@0/pcie@1c00000/pcie@0/wifi@0'
    if 'pci17cb,1103' not in run('fdtget', '-t', 's', board, node, 'compatible').decode().split():
        raise ValueError('Missing MIX WLAN device in kernel DTB')
    properties = ('mac-address', 'local-mac-address')
    existing = run('fdtget', '-p', board, node).decode().splitlines()
    if mode == 'generic':
        for prop in properties:
            if prop in existing:
                run('fdtput', '-d', board, node, prop)
        return

    # ABL can supply a boot DTB from a different OS. Only a matching MIX
    # wireless node can provide the identity for a same-unit recovery.
    addresses = set()
    if (b'iqiyi,a081' in run('fdtget', '-t', 's', '-d', '', baseline, '/', 'compatible').split()
            and b'pci17cb,1103' in run('fdtget', '-t', 's', '-d', '', baseline, node, 'compatible').split()):
        for prop in properties:
            cells = run('fdtget', '-t', 'bx', '-d', '', baseline, node, prop).split()
            if cells:
                value = bytes(int(cell, 16) for cell in cells)
                if value != bytes(6):
                    addresses.add(value)
    if address_file is not None:
        text = address_file.read_text().strip()
        if not re.fullmatch(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', text):
            raise ValueError('Invalid private WLAN address file')
        addresses.add(bytes.fromhex(text.replace(':', '')))
    if len(addresses) != 1:
        raise ValueError('Missing or conflicting same-device WLAN address')
    addr = addresses.pop()
    if len(addr) != 6 or not any(addr) or addr[0] & 1:
        raise ValueError('Expected a nonzero unicast WLAN address')
    # Linux gives mac-address priority. Keep the factory value in one place.
    if 'mac-address' in existing:
        run('fdtput', '-d', board, node, 'mac-address')
    run('fdtput', '-t', 'bx', board, node, 'local-mac-address', *[f'{b:02x}' for b in addr])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('source', 'artifacts', 'ramdisk', 'baseline', 'transport', 'output'):
        p.add_argument('--' + name, required=True, type=Path)
    p.add_argument('--ramdisk-sha256', required=True)
    p.add_argument('--baseline-sha256', required=True)
    wlan = p.add_mutually_exclusive_group()
    wlan.add_argument('--wlan-identity', choices=('baseline', 'generic'),
                      help='MIX: inherit the same unit WLAN address or produce a shareable WLAN DTB')
    wlan.add_argument('--wlan-mac-file', type=Path,
                      help='MIX: verified same-unit factory address for a private recovery')
    a = p.parse_args()
    if a.output.exists():
        p.error('Use a new output directory')
    if sha(a.baseline) != a.baseline_sha256 or sha(a.ramdisk) != a.ramdisk_sha256:
        p.error('Baseline or initramfs digest mismatch')
    source = a.source.resolve()
    commit = run('git', '-C', source, 'rev-parse', 'HEAD').decode().strip()
    if run('git', '-C', source, 'status', '--porcelain').strip():
        p.error('Kernel source must be committed and clean')
    if (a.artifacts / 'source-commit').read_text().strip() != commit:
        p.error('Kernel artifacts do not select the current source commit')
    subprocess.run(['sha256sum', '--check', 'SHA256SUMS'], cwd=a.artifacts,
                   check=True, stdout=subprocess.DEVNULL)
    transport = json.loads(a.transport.read_text())
    is_mix = transport['compatible'] == 'iqiyi,a081'
    wlan_selected = a.wlan_identity is not None or a.wlan_mac_file is not None
    if is_mix and not wlan_selected:
        p.error('MIX requires --wlan-identity baseline|generic or --wlan-mac-file FILE')
    if wlan_selected and not is_mix:
        p.error('The WLAN identity options apply only to MIX')
    image = a.artifacts / 'Image'
    footprint = struct.unpack_from('<Q', image.read_bytes(), 16)[0]
    # These offsets are the established SM8250 ABL transport contract. Reject
    # another header instead of silently applying them to a different loader.
    header = a.baseline.read_bytes()[:4096]
    if (header[:8] != b'ANDROID!' or struct.unpack_from('<I', header, 40)[0] != 2
            or struct.unpack_from('<I', header, 36)[0] != 4096
            or struct.unpack_from('<I', header, 12)[0] != 0x8000
            or struct.unpack_from('<I', header, 20)[0] != 0x1000000
            or struct.unpack_from('<Q', header, 1652)[0] != 0x1f00000):
        p.error('Unrecognized boot header layout')
    if not 0 < footprint <= 0xf80000 or a.ramdisk.stat().st_size >= 0xf00000:
        p.error('Kernel/initramfs exceed the verified ABL load windows')
    out = a.output.resolve()
    out.mkdir(parents=True)
    args = [x.decode() for x in run('unpack_bootimg', '--boot_img', a.baseline,
            '--out', out / 'stock', '--format', 'mkbootimg', '-0').rstrip(b'\0').split(b'\0')]
    board = out / 'board.dtb'
    shutil.copyfile(a.artifacts / 'source.dtb', board)
    compatibles = run('fdtget', '-t', 's', board, '/', 'compatible').decode().split()
    if transport['compatible'] not in compatibles:
        p.error('Board DTB does not match the selected device')
    if is_mix:
        configure_mix_wlan(board, out / 'stock' / 'dtb', a.wlan_identity, a.wlan_mac_file)
    for prop in ('qcom,msm-id', 'qcom,pmic-id'):
        values = transport[prop]
        if not values or any(type(v) is not int or not 0 <= v <= 0xffffffff for v in values):
            p.error('Invalid boot transport cells')
        run('fdtput', '-t', 'x', board, '/', prop, *[f'{v:x}' for v in values])
    cmdline = transport['cmdline']
    run('fdtput', '-t', 's', board, '/chosen', 'bootargs', cmdline)
    noop = out / 'noop.dts'
    noop.write_text('/dts-v1/; /plugin/;\n/ { fragment@0 { target-path = "/"; __overlay__ {}; }; };\n')
    overlay = out / 'noop.dtbo'
    run('dtc', '-I', 'dts', '-O', 'dtb', '-o', overlay, noop)
    payload = overlay.read_bytes()
    table = out / 'recovery-dtbo.img'
    table.write_bytes(struct.pack('>8I', 0xd7b7ab1e, 64 + len(payload), 32, 32, 1, 32, 4096, 0)
                      + struct.pack('>8I', len(payload), 64, 0, 0, 0, 0, 0, 0) + payload)
    run('fdtoverlay', '-i', board, '-o', out / 'overlay-check.dtb', overlay)
    if run('dtc', '-I', 'dtb', '-O', 'dts', '-s', board) != run(
            'dtc', '-I', 'dtb', '-O', 'dts', '-s', out / 'overlay-check.dtb'):
        p.error('Recovery overlay altered the board description')
    for option, value in (('--kernel', image.resolve()), ('--ramdisk', a.ramdisk.resolve()),
                          ('--dtb', board), ('--recovery_dtbo', table), ('--cmdline', cmdline)):
        if option in args:
            args[args.index(option) + 1] = str(value)
        else:
            args.extend((option, str(value)))
    candidate = out / 'recovery.img'
    run('mkbootimg', *args, '--output', candidate)
    if candidate.stat().st_size > a.baseline.stat().st_size:
        p.error('Candidate exceeds the original recovery partition size')
    padded = out / 'recovery.bin'
    padded.write_bytes(candidate.read_bytes().ljust(a.baseline.stat().st_size, b'\0'))
    run('unpack_bootimg', '--boot_img', padded, '--out', out / 'roundtrip')
    for name, original in (('kernel', image), ('ramdisk', a.ramdisk), ('dtb', board), ('recovery_dtbo', table)):
        if sha(out / 'roundtrip' / name) != sha(original):
            p.error('Boot image roundtrip mismatch: ' + name)
    result = {'source_commit': commit, 'compatible': transport['compatible'],
              'baseline_sha256': sha(a.baseline), 'ramdisk_sha256': sha(a.ramdisk),
              'transport_sha256': sha(a.transport), 'kernel_memory_bytes': footprint,
              'recovery_sha256': sha(padded), 'bytes': padded.stat().st_size,
              'roundtrip_verified': True, 'overlay_noop_verified': True,
              'device_tested': False, 'device_write_performed': False}
    (out / 'manifest.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
