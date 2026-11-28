r"""W43S -- the handset over USB, without Picsel.

This phone has no Qualcomm port manager and AT$QCDMG answers ERROR. Sony's
port switch gives the whole cable pipe to the au cable-command layer, and
gives DIAG nothing until NV 0x21F3 reads 3

dump_fs copies the filesystem over DIAG. When that item is not set it opens
DIAG first, by a five-step chain through the cable layer's maker line, and
then stores the item so no later run needs the chain. enable_diag is that
opening on its own, and is optional.

The chain costs a restart: one of its steps starts a service application
whose timer expires some seconds later and takes the phone with it. Storing
the item is what stops that mattering.
"""
import os
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
#   run straight (`python3 w43s.py`) for the selftest, which needs no handset
#   and must not need the tool's own import path set up first
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))

from audlib import usbtty                                           # noqa: E402

MDLM = (0x02, 0x0A)                    # class, subclass of the au cable pipe

# The chain, in order. These are not arbitrary bytes: the phone checks the
# parity of each payload byte, its high nibble, and a two-byte marker, so an
# edit here is an edit to a protocol. selftest() pins them.
CHAIN_1C = bytes([0x1C, 0x05])                              # cable mode
CHAIN_69 = bytes([0x69])                                    # start the service app
CHAIN_1C_SERIAL = bytes([0x1C, 0x02, 0x08, 0x08, 0x05])     # raw mode

# makerLine's row 0x8E (table 0x005BB210): argument size 10, frame length 12,
# handler 0x0030DD3F. The compare at 0x0031E49D tests the ten bytes against
# 0x005BE830, which holds "OpenSesame" backwards.
MAKER_LOGIN = b'emaseSnepO'
MAKER_8E = 0x8E
MAKER_BODY_LEN = 12                    # [b0][command][ten arguments]
MAKER_ACK = bytes([0x00, 0x04, MAKER_8E])   # what 0x0030CEAD sends on a match

NV_PORT_SHARE = 0x21F3                 # 3 = share the USB stream with DIAG

# ------------------------------------------------------------------- DIAG
DIAG_ERR = {0x11: 'bad command', 0x12: 'bad parameter', 0x13: 'bad command',
            0x14: 'bad parameter', 0x15: 'bad length', 0x18: 'bad mode',
            0x42: 'refused: a protected item while locked',
            0x47: 'bad security mode'}
DIAG_VERNO, DIAG_NV_READ, DIAG_NV_WRITE = 0x00, 0x26, 0x27
SUBSYS, FS = 0x4B, 0x13
FS_HELLO, FS_OPEN, FS_CLOSE, FS_READ = 0, 2, 3, 4
FS_OPENDIR, FS_READDIR, FS_CLOSEDIR = 0x0B, 0x0C, 0x0D
FS_RENAME, FS_STAT, FS_GET = 0x0E, 0x0F, 0x1B
READ_MAX = 0x400

#   A refused path comes back as this EFS2 command carrying the request, not
#   as an error code. It is a well-formed frame for the right subsystem, so a
#   reader has to match the command as well or it reads one as an answer.
FS_PATH_REFUSED = 0x1C

#   Extensions a name-based path check can refuse. Nothing has needed the
#   rename route on this phone, since /brew is accepted whole; it is kept for
#   one that refuses.
FORBIDDEN = (b'.mif', b'.mod', b'.sig', b'.bar')
JOURNAL = os.path.join(HERE, '.pending_renames')


class Log:
    def __init__(self, path):
        self.f = open(path, 'w', encoding='utf-8') if path else None

    def __call__(self, fmt='', *a):
        line = (fmt % a) if a else fmt
        print(line)
        if self.f:
            self.f.write(line + '\n')
            self.f.flush()

    def quiet(self, fmt='', *a):
        """To the log file only: a walk of thousands of files must not scroll
        the terminal, but the record has to keep every operation."""
        if self.f:
            self.f.write(((fmt % a) if a else fmt) + '\n')

    def data(self, tag, b):
        """Hex, to the log file only. Every byte in and out is worth keeping
        and none of it is worth showing: the terminal gets verdicts."""
        if not b:
            self.quiet('  %s (nothing)', tag)
            return
        b = bytes(b)
        for i in range(0, len(b), 16):
            row = b[i:i + 16]
            self.quiet('  %s %04X  %-47s  %s', tag, i, row.hex(' '),
                       ''.join(chr(c) if 32 <= c < 127 else '.' for c in row))


def show(b):
    return b.decode('latin1', 'replace') if isinstance(b, bytes) else b


def is_timeout(e):
    return getattr(e, 'errno', None) in (110, 60, 10060) or 'time' in str(e).lower()


def layout(dev, log, ext):
    """Decode the active configuration by class, never by position.
    -> {'ext': (intf, out, in), 'mdm': ..., 'acm': ...}"""
    import usb.core
    import usb.util
    try:
        cfg = dev.get_active_configuration()
    except usb.core.USBError:
        dev.set_configuration()
        cfg = dev.get_active_configuration()
    found = {}
    log.quiet('%04X:%04X  configuration %d, %d interface(s)', dev.idVendor, dev.idProduct,
              cfg.bConfigurationValue, cfg.bNumInterfaces)
    for i in cfg:
        eps, ep_out, ep_in = [], None, None
        for e in i:
            kind = ('ctrl', 'iso', 'bulk', 'int')[e.bmAttributes & 3]
            eps.append('%s 0x%02X' % (kind, e.bEndpointAddress))
            if kind == 'bulk':
                if usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN:
                    ep_in = e.bEndpointAddress
                else:
                    ep_out = e.bEndpointAddress
        log.quiet('  intf %d  %02X/%02X/%02X  %s', i.bInterfaceNumber, i.bInterfaceClass,
                  i.bInterfaceSubClass, i.bInterfaceProtocol, ', '.join(eps) or '-')
        cls = (i.bInterfaceClass, i.bInterfaceSubClass)
        if cls == MDLM and ep_out and ep_in:
            found['ext'] = (i.bInterfaceNumber, ep_out, ep_in)
        elif i.bInterfaceClass == 0x0A and ep_out and ep_in:
            found['mdm'] = (i.bInterfaceNumber, ep_out, ep_in)
        elif cls == (0x02, 0x02):
            found['acm'] = (i.bInterfaceNumber, None, None)
    if 'ext' in found and found['ext'] != tuple(ext):
        log('  note: the cable pipe is intf %d 0x%02X/0x%02X, the manifest says %d 0x%02X/0x%02X',
            *(found['ext'] + tuple(ext)))
    return found


class Pipe:
    """One claimed interface and its bulk pair."""

    def __init__(self, dev, log, name, intf, ep_out, ep_in, also=()):
        import usb.util
        self.dev, self.log, self.name = dev, log, name
        self.intf, self.ep_out, self.ep_in = intf, ep_out, ep_in
        self.detached = []
        for n in (intf,) + tuple(n for n in also if n is not None):
            try:
                if dev.is_kernel_driver_active(n):
                    dev.detach_kernel_driver(n)
                    self.detached.append(n)
            except Exception:
                pass
        usb.util.claim_interface(dev, intf)

    def write(self, data, show_it=True):
        if show_it:
            self.log.data('%s >' % self.name, data)
        self.dev.write(self.ep_out, data, timeout=3000)

    def read(self, seconds, quiet=0.4, show_it=True):
        import usb.core
        buf, end, last = bytearray(), time.time() + seconds, None
        while time.time() < end:
            try:
                chunk = self.dev.read(self.ep_in, 16384, timeout=100)
                if len(chunk):
                    buf += bytes(chunk)
                    last = time.time()
            except usb.core.USBError as e:
                if not is_timeout(e):
                    self.log('  [%s] read error: %s', self.name, e)
                    break
            if last is not None and time.time() - last > quiet:
                break
        if show_it:
            self.log.data('%s <' % self.name, buf)
        return bytes(buf)

    def close(self):
        import usb.util
        try:
            usb.util.release_interface(self.dev, self.intf)
        except Exception:
            pass
        for n in self.detached:
            try:
                self.dev.attach_kernel_driver(n)
            except Exception:
                pass


# ----------------------------------------------------------------- framing
def crc16(data):
    """CRC-CCITT, reflected 0x8408, start 0xFFFF, inverted. Both of this
    build's own tables are this polynomial: the u32 one at 0x005BB684 that
    makerLine's framer drives, and the u16 one at 0x01795418 that its
    de-framer checks with. DIAG's HDLC is the same CRC again."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def _escape(body):
    out = bytearray()
    for byte in body:
        if byte in (0x7D, 0x7E):
            out += bytes((0x7D, byte ^ 0x20))
        else:
            out.append(byte)
    return out


def hdlc(payload):
    """A DIAG frame: the payload, its CRC low byte first, one closing flag."""
    return bytes(_escape(payload + struct.pack('<H', crc16(payload))) + b'\x7e')


def maker_frame(cmd, args, b0=0x00):
    """A makerLine frame: an opening flag, the escaped body and CRC, a closing
    flag.

    Both flags are needed. The phone cuts a message at every 0x7E, so the
    opening flag arrives on its own and is what arms the de-framer; without
    it a correct frame is dropped in silence. The CRC goes little-endian.
    """
    body = bytes([b0, cmd]) + bytes(args)
    if len(body) != MAKER_BODY_LEN:
        raise ValueError('row %02X wants a body of %d bytes, not %d'
                         % (cmd, MAKER_BODY_LEN, len(body)))
    return bytes(b'\x7e' + _escape(body + struct.pack('<H', crc16(body))) + b'\x7e')


def split_frames(buf):
    """Consume every complete frame in `buf` -> [payload] with a good CRC."""
    out = []
    while True:
        i = buf.find(b'\x7e')
        if i < 0:
            return out
        raw, del_to = bytes(buf[:i]), i + 1
        del buf[:del_to]
        if not raw:
            continue
        body, esc = bytearray(), False
        for byte in raw:
            if esc:
                body.append(byte ^ 0x20)
                esc = False
            elif byte == 0x7D:
                esc = True
            else:
                body.append(byte)
        if len(body) < 3:
            continue
        payload, crc = bytes(body[:-2]), struct.unpack('<H', body[-2:])[0]
        if crc16(payload) == crc:
            out.append(payload)


class Refused(Exception):
    """DIAG answered with an error frame quoting the request."""

    def __init__(self, code):
        Exception.__init__(self, DIAG_ERR.get(code, 'error 0x%02X' % code))
        self.code = code


class Silent(Exception):
    def __str__(self):
        return 'no answer'


class Skip(Exception):
    pass


class PathRefused(Exception):
    """The firmware's path check (0x015B588F) refused this name: a table of
    prefixes and callbacks at RAM 0x03072D90. The image could not say whether
    that table is ever filled -- its count is .bss with no registrar found --
    so this exception existing at all is a hardware finding."""

    def __str__(self):
        return 'refused'


def fs_req(code, body=b''):
    return struct.pack('<BBH', SUBSYS, FS, code) + body


def match(body, payload):
    """What an arriving frame is, for a request: 'answer', 'refused' (an error
    frame quoting it), 'path' (the path check turned the name down) or 'skip'.

    A subsystem frame has to match the subsystem and the command, not just the
    first byte: that byte is 0x4B for all of them, refusals and unasked-for
    frames included.
    """
    if not body:
        return 'skip'
    if body[0] in DIAG_ERR and body[1:2] == payload[:1]:
        return 'refused'
    if body[0] != payload[0]:
        return 'skip'
    if payload[0] == SUBSYS:
        if len(body) < 4 or len(payload) < 4 or body[1] != payload[1]:
            return 'skip'
        cmd = struct.unpack_from('<H', body, 2)[0]
        want = struct.unpack_from('<H', payload, 2)[0]
        if cmd == FS_PATH_REFUSED and want != FS_PATH_REFUSED:
            return 'path'
        if cmd != want:
            return 'skip'
    return 'answer'


def _un(fmt, buf, off):
    """unpack_from that complains in a way a walk can carry on from, rather
    than stopping a walk partway through."""
    need = off + struct.calcsize(fmt)
    if len(buf) < need:
        raise OSError(0, 'short answer: %d bytes, needed %d' % (len(buf), need))
    return struct.unpack_from(fmt, buf, off)


class Diag:
    """DIAG requests on the cable pipe, and the EFS2 requests.

    Once the sharing flag or NV 0x21F3 is set, the port switch (0x0189FCF9)
    sends a chunk whose first byte is NOT 0x7E to DIAG, and every request
    below begins with its command byte, so they all arrive.
    """

    def __init__(self, pipe, log=None):
        self.dev, self.ep_out, self.ep_in = pipe.dev, pipe.ep_out, pipe.ep_in
        self.log = log
        self.buf = bytearray()
        self.calls = 0

    def drain(self, seconds=0.3):
        import usb.core
        end = time.time() + seconds
        while time.time() < end:
            try:
                self.dev.read(self.ep_in, 16384, timeout=100)
            except usb.core.USBError as e:
                if not is_timeout(e):
                    raise
        del self.buf[:]

    def one(self, payload, seconds=3.0):
        """-> the answer: a frame whose first byte is the request's. An error
        frame quoting the request raises Refused, no answer Silent.

        DIAG also sends log and event frames unasked, so this waits for one
        that matches rather than for the next frame of any kind.
        """
        import usb.core
        self.calls += 1
        if self.log:
            self.log.quiet('> %s', payload[:16].hex(' '))
        self.dev.write(self.ep_out, hdlc(payload), timeout=3000)
        end = time.time() + seconds
        while time.time() < end:
            try:
                self.buf += bytes(self.dev.read(self.ep_in, 16384, timeout=200))
            except usb.core.USBError as e:
                if not is_timeout(e):
                    raise
                continue
            for body in split_frames(self.buf):
                verdict = match(body, payload)
                if verdict == 'refused':
                    raise Refused(body[0])
                if verdict == 'path':
                    raise PathRefused()
                if verdict == 'answer':
                    if self.log:
                        self.log.quiet('< %s', body[:16].hex(' '))
                    return body
        raise Silent()

    # -- identity and NV ---------------------------------------------------
    def verno(self):
        """-> (date, time) the handset reports. 0x00 has no security check."""
        r = self.one(bytes([DIAG_VERNO]))
        return (bytes(r[1:12]).rstrip(b'\0'), bytes(r[12:20]).rstrip(b'\0'))

    def nv_read(self, item):
        r = self.one(bytes([DIAG_NV_READ]) + struct.pack('<H', item) + b'\0' * 0x82)
        status = _un('<H', r, 0x83)[0]
        if status:
            raise OSError(status, 'nv read 0x%04X' % item)
        return bytes(r[3:0x83])

    def nv_write(self, item, value):
        """A FLASH WRITE. 0x01625891 refuses items 0x51F, 0xCB4 and 0xD86
        outright, and a protected list with 0x42 while the security state is
        1; NV 0x21F3 is on none of the three."""
        payload = (bytes([DIAG_NV_WRITE]) + struct.pack('<H', item)
                   + bytes(value).ljust(0x80, b'\0') + b'\0\0')
        r = self.one(payload)
        status = _un('<H', r, 0x83)[0]
        if status:
            raise OSError(status, 'nv write 0x%04X' % item)

    # -- EFS2 --------------------------------------------------------------
    def hello(self):
        """Six windows, three version words, feature bits. Also closes what a
        previous session left open."""
        return self.one(fs_req(FS_HELLO, struct.pack(
            '<10I', *([0x100000] * 6 + [1, 1, 1, 0xFFFFFFFF]))))

    def listdir(self, path):
        """-> [(name, type, mode, size, mtime)]. Raises Refused / OSError.

        0x015D60FB lays the answer out as dirp, seq, errno, type, mode, size,
        three times, then the name at +0x28; the end of a directory is
        errno 0 with an empty name, not an error.
        """
        r = self.one(fs_req(FS_OPENDIR, path + b'\0'))
        dirp, err = _un('<Ii', r, 4)
        if dirp == 0:
            raise OSError(err, 'opendir')
        out, seq = [], 1
        try:
            while True:
                r = self.one(fs_req(FS_READDIR, struct.pack('<Ii', dirp, seq)))
                _, _, err, typ, mode, size, _, mtime, _ = _un('<Ii7i', r, 4)
                name = bytes(r[0x28:]).split(b'\0')[0]
                if err or not name:
                    break
                if name not in (b'.', b'..'):
                    out.append((name, typ, mode & 0xFFFFFFFF, size, mtime))
                seq += 1
                if seq > 8192:
                    break
        finally:
            try:
                self.one(fs_req(FS_CLOSEDIR, struct.pack('<I', dirp)))
            except (Refused, Silent):
                pass
        return out

    def exists(self, path):
        r = self.one(fs_req(FS_STAT, path + b'\0'))
        err = _un('<i', r, 4)[0]
        if err == 2:
            return False
        if err:
            raise OSError(err, 'stat')
        return True

    def fetch(self, path, dest):
        """Copy one file -> bytes written. Raises Refused / OSError.
        A read shorter than READ_MAX is the end, so the size readdir gave is
        never relied on."""
        r = self.one(fs_req(FS_OPEN, struct.pack('<ii', 0, 0) + path + b'\0'))
        fd, err = _un('<ii', r, 4)
        if fd < 0:
            raise OSError(err, 'open')
        n = 0
        try:
            with open(dest, 'wb') as f:
                while True:
                    r = self.one(fs_req(FS_READ, struct.pack('<iII', fd, READ_MAX, n)))
                    _, _, got, err = _un('<iIii', r, 4)
                    if got < 0:
                        raise OSError(err, 'read')
                    f.write(r[0x14:0x14 + got])
                    n += got
                    if got < READ_MAX:
                        return n
        finally:
            try:
                self.one(fs_req(FS_CLOSE, struct.pack('<i', fd)))
            except (Refused, Silent):
                pass

    def getitem(self, path, dest):
        """An EFS2 item that is neither file, directory nor link: up to
        READ_MAX bytes in one get-by-path."""
        r = self.one(fs_req(FS_GET, struct.pack('<II', READ_MAX, len(path) + 1)
                            + path + b'\0'))
        got, err = _un('<ii', r, 4)
        if got < 0:
            raise OSError(err, 'get')
        with open(dest, 'wb') as f:
            f.write(r[0x0C:0x0C + got])
        return got

    def rename(self, old, new):
        r = self.one(fs_req(FS_RENAME, old + b'\0' + new + b'\0'), 10.0)
        err = _un('<i', r, 4)[0]
        if err:
            raise OSError(err, 'rename')


def join(d, name):
    return name if d in (b'', b'/') else d.rstrip(b'/') + b'/' + name


#   Never asked for. Each was tried on a handset and answered the same way
#   every time, so a request is only a round trip spent to be told no.
NEVER_ASK = {
    b'nvm': 'NV items, skipped',
    b'$sys': 'skipped',
    b'.efs_private': 'refused',
    b'dev.null': 'a device node',
}

#   Sent with a leading slash: the phone's path check refuses `brew` and
#   accepts `/brew`.
ABSOLUTE = (b'brew',)


def head(path):
    return path.lstrip(b'/').split(b'/')[0]


def never_ask(path):
    """-> why this path is not worth a request, or None."""
    return NEVER_ASK.get(head(path))


def wire(path):
    """The form to put on the wire, which is not always the form to report."""
    if head(path) in ABSOLUTE and not path.startswith(b'/'):
        return b'/' + path
    return path


def pending():
    if not os.path.exists(JOURNAL):
        return []
    out = []
    with open(JOURNAL, 'rb') as f:
        for line in f:
            parts = line.rstrip(b'\n').split(b'\t')
            if len(parts) == 2:
                out.append((parts[0], parts[1]))
    return out


def _journal(pairs):
    if not pairs:
        if os.path.exists(JOURNAL):
            os.remove(JOURNAL)
        return
    with open(JOURNAL, 'wb') as f:
        for old, tmp in pairs:
            f.write(old + b'\t' + tmp + b'\n')


class Copy:
    """Copies EFS2 trees into `out`, keeping every entry that was not copied."""

    def __init__(self, diag, log, out):
        self.diag, self.log = diag, log
        self.out = os.fsencode(out)
        self.failed = {}
        self.refused = []               # what the path check turned down

    def fail(self, path, why):
        self.failed[path] = why
        self.log('  %-60s  %s', path, why)

    def alive(self):
        """Is the phone still answering? A request can go quiet because the
        phone is busy or because the link has gone, and the two look the
        same; a version request tells them apart, since it has no checks and
        no side effect."""
        try:
            self.diag.verno()
            return True
        except (Refused, Silent, OSError):
            return False

    def not_copied(self):
        return [(p, why) for p, why in self.failed.items()
                if p.endswith('/') or not os.path.exists(os.path.join(self.out, os.fsencode(p)))]

    def walk(self, top):
        """Yield (path, type, mode, size, mtime) for everything under top.

        Every entry of a directory is read before any descent, since the phone
        allows only four open at once. NEVER_ASK entries are neither listed
        nor descended into.
        """
        todo = [top]
        while todo:
            d = todo.pop()
            try:
                entries = self.diag.listdir(wire(d))
            except PathRefused:
                self.fail(show(d) + '/', 'refused')
                self.refused.append(d)
                continue
            except Refused as e:
                self.fail(show(d) + '/', 'REFUSED (%s)' % e)
                continue
            except OSError as e:
                self.fail(show(d) + '/', 'errno %d on %s' % (e.errno, e.strerror))
                continue
            except Silent:
                if not self.alive():
                    self.fail(show(d) + '/', 'no answer, and the phone has stopped')
                    return
                self.fail(show(d) + '/', 'no answer')
                continue
            for name, typ, mode, size, mtime in sorted(entries):
                p = join(d, name)
                why = never_ask(p)
                if why:
                    self.fail(show(p) + ('/' if typ == 1 else ''), why)
                    continue
                yield p, typ, mode, size, mtime
                if typ == 1:
                    todo.append(p)

    def renamed(self, path, dest):
        """Rename a file refused by its name, copy it, rename it back. The
        pair is journalled on the host before the rename, so a run that dies
        mid-way can be put back. Unused unless W43S turns out to refuse names
        at all -- see FORBIDDEN."""
        d, _, name = path.rpartition(b'/')
        if any(x in d for x in FORBIDDEN):
            raise Skip('its directory name has a refused extension')
        tmp = join(d, name.replace(b'.', b'_') + b'__dgr')
        if self.diag.exists(tmp):
            raise Skip('the temporary name %s already exists' % show(tmp))
        _journal(pending() + [(path, tmp)])
        try:
            self.diag.rename(path, tmp)
        except (Refused, OSError):
            _journal([p for p in pending() if p != (path, tmp)])
            raise
        try:
            return self.diag.fetch(tmp, dest)
        finally:
            try:
                self.diag.rename(tmp, path)
                _journal([p for p in pending() if p != (path, tmp)])
            except (Refused, OSError, Silent) as e:
                self.log('  !! %s was NOT renamed back from %s: %s',
                         show(path), show(tmp), e)
                raise

    def restore(self):
        """Put back what a broken run left renamed. -> True when none is left."""
        left = []
        for old, tmp in pending():
            try:
                if self.diag.exists(old):
                    self.log('  %s is in place', show(old))
                elif self.diag.exists(tmp):
                    self.diag.rename(tmp, old)
                    self.log('  %s -> %s  put back', show(tmp), show(old))
                else:
                    self.log('  !! neither %s nor %s exists', show(old), show(tmp))
                    left.append((old, tmp))
            except (Refused, OSError, Silent) as e:
                self.log('  !! %s could not be put back: %s', show(tmp), e)
                left.append((old, tmp))
        _journal(left)
        return not left

    def get(self, top, rename=False):
        """Copy the tree under top. One line a file. -> exit code."""
        self.diag.hello()
        os.makedirs(self.out, exist_ok=True)
        if pending():
            self.log('a previous run left renamed files. restoring...')
            if not self.restore():
                self.log('not continuing while files are out of place.')
                return 1
        ok = nbytes = bad = 0
        for p, typ, mode, size, mtime in self.walk(top):
            dest = os.path.join(self.out, p.lstrip(b'/'))
            if typ == 1:
                os.makedirs(dest, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(dest) or b'.', exist_ok=True)
            try:
                n = self.diag.fetch(wire(p), dest) if typ in (0, 2) \
                    else self.diag.getitem(wire(p), dest)
                self.log('  %-60s  %d bytes', show(p), n)
                ok += 1
                nbytes += n
            except (PathRefused, Refused) as e:
                if os.path.exists(dest):
                    os.remove(dest)
                refusal = 'refused' if isinstance(e, PathRefused) \
                    else 'REFUSED (%s)' % e
                if not (rename and typ == 0):
                    self.fail(show(p), refusal)
                    self.refused.append(p)
                    bad += 1
                    continue
                try:
                    n = self.renamed(p, dest)
                    self.log('  %-60s  %d bytes  (renamed, copied, renamed back)', show(p), n)
                    ok += 1
                    nbytes += n
                except (PathRefused, Refused) as e2:
                    self.fail(show(p), '%s, also when renamed (%s)' % (refusal, e2))
                    bad += 1
                except Skip as e2:
                    self.fail(show(p), '%s; not renamed: %s' % (refusal, e2))
                    bad += 1
                except OSError as e2:
                    self.fail(show(p), 'errno %d on %s' % (e2.errno, e2.strerror))
                    bad += 1
                except Silent:
                    if not self.alive():
                        self.fail(show(p), 'no answer, and the phone has stopped')
                        return 1
                    self.fail(show(p), 'no answer')
                    bad += 1
                if pending():
                    self.log('stopping: a file is still under its temporary name.')
                    return 1
            except OSError as e:
                self.fail(show(p), 'errno %d on %s' % (e.errno, e.strerror))
                bad += 1
            except Silent:
                #   busy or gone? ask, and on a busy phone give the file one
                #   more go before writing it off
                if not self.alive():
                    self.fail(show(p), 'no answer, and the phone has stopped')
                    return 1
                try:
                    n = self.diag.fetch(wire(p), dest) if typ in (0, 2) \
                        else self.diag.getitem(wire(p), dest)
                    self.log('  %-60s  %d bytes  (second try)', show(p), n)
                    ok += 1
                    nbytes += n
                except (PathRefused, Refused, OSError, Silent) as e:
                    self.fail(show(p), 'no answer, and %s on a second try' % e)
                    bad += 1
        self.log('%d file(s) copied, %d bytes, %d not readable', ok, nbytes, bad)
        return 0


class Session(object):
    """The cable pipe, and DIAG on it.

    There is no shell to leave and no port map to give back: DIAG shares this
    one pipe, so close() only releases the interface.
    """

    def __init__(self, mod, outdir, name):
        self.usb = usbtty.spec(mod['usb'])
        self.outdir, self.name = outdir, name
        self.log = self.dev = self.found = self.ext = None
        self.rc = 1

    def open(self, prompt, need=('ext',)):
        """-> True with the cable pipe claimed. On False, self.rc says why."""
        print(prompt)
        try:
            input()
        except EOFError:
            print('!! no operator at the terminal, nothing sent.')
            return False
        try:
            import usb.core
        except ImportError:
            print('!! pyusb is missing. From the tool directory:')
            print('     sudo python3 -m venv .venv')
            print('     sudo .venv/bin/pip install -r requirements.txt')
            self.rc = 2
            return False
        for pid in self.usb['pid']:
            self.dev = usb.core.find(idVendor=self.usb['vid'], idProduct=pid)
            if self.dev is not None:
                break
        if self.dev is None:
            print('!! %s not found on USB. The phone must be on, at the standby screen,'
                  % usbtty.ids(self.usb))
            print('   with the cable in and USB set to data transfer')
            print('   Nothing sent.')
            self.rc = 2
            return False

        os.makedirs(self.outdir, exist_ok=True)
        self.log = Log(os.path.join(self.outdir, '%s.log' % self.name))
        self.found = layout(self.dev, self.log,
                            (self.usb['intf'], self.usb['ep_out'], self.usb['ep_in']))
        missing = [n for n in need if n not in self.found]
        if missing:
            #   one line each, which is also what removes the ' or ' that
            #   never appeared anyway: `need` is a single name at every call
            for n in missing:
                self.log('!! no %s interface', n)
            return False
        self.ext = Pipe(self.dev, self.log, 'ext', *self.found['ext'])
        self.ext.read(1.5, quiet=1.5, show_it=False)     # whatever was queued
        return True

    # -- the chain ---------------------------------------------------------
    def _step(self, what, frame, seconds, expect=None):
        self.log(what)
        self.log.quiet('  %s', frame.hex(' '))
        self.ext.write(frame)
        got = self.ext.read(seconds, quiet=0.2)
        if expect is not None and not got.startswith(expect):
            self.log('  !! expected %s back', expect.hex(' '))
            return None
        return got

    def chain(self):
        """The five steps to the maker line and the log-in. -> True on the
        acknowledgement. From step 2 the handset is on a timer of about
        eleven seconds, so nothing below waits long."""
        log = self.log
        if self._step('cable mode', CHAIN_1C, 2.0, CHAIN_1C) is None:
            log('  -> no answer. reboot/replug and try again.')
            return False
        if self._step('start the service app', CHAIN_69, 1.0, CHAIN_69) is None:
            log('  -> no answer. reboot/replug and try again')
            return False
        if self._step('raw mode', CHAIN_1C_SERIAL, 1.0) is None:
            log('  -> no answer.')
            return False
        got = self._step('maker log-in', maker_frame(MAKER_8E, MAKER_LOGIN), 1.5)
        if got and MAKER_ACK in got:
            log('  -> DIAG opened successfully')
            return True
        log('  -> DIAG open not acknowledged. reboot/replug and try again')
        return False

    def diag(self, check=True, quiet=False):
        """-> a Diag on the cable pipe, or None when DIAG does not answer.
        `quiet` for the first look, where no answer is an ordinary outcome
        and not a problem to report."""
        d = Diag(self.ext, self.log)
        d.drain()
        if not check:
            return d
        try:
            date, tm = d.verno()
        except (Refused, Silent) as e:
            if quiet:
                self.log()
                self.log('Opening DIAG...')
                return None
            self.log('!! DIAG does not answer (%s).', e)
            return None
        self.log()
        self.log('DIAG answer: build %s %s', show(date), show(tm))
        return d

    def persist(self, diag):
        """Store NV 0x21F3 = 3. ONE FLASH WRITE, and the read-back is the
        proof rather than the write's own status."""
        log = self.log
        log()
        log('NV 0x%04X = 3  (the port setting, in flash)', NV_PORT_SHARE)
        try:
            if diag.nv_read(NV_PORT_SHARE)[0] == 3:
                log('  -> already set.')
                return True
            diag.nv_write(NV_PORT_SHARE, b'\x03')
            after = diag.nv_read(NV_PORT_SHARE)
        except (Refused, OSError, Silent) as e:
            log('  -> not stored: %s', e)
            return False
        if after[0] == 3:
            log('  -> stored.')
            return True
        log('  -> the write was accepted but reads back %s.', after[:4].hex(' '))
        return False

    def _find(self):
        import usb.core
        for pid in self.usb['pid']:
            dev = usb.core.find(idVendor=self.usb['vid'], idProduct=pid)
            if dev is not None:
                return dev
        return None

    def wait_reboot(self, gone_for=90.0, back_in=180.0):
        """Wait for the phone to leave the bus and come back, then claim the
        pipe again. -> True when it is back and claimed."""
        import sys as _sys
        if self.ext is not None:
            self.ext.close()                # let go before it drops off
            self.ext = None
        self.log()
        self.log('the phone restarts by itself now. waiting for it to come back')
        spin, t0 = 0, time.time()

        def dots():
            #   three dots that fill and clear, on one line, so a long wait
            #   reads as progress rather than a hang
            n = spin % 4
            _sys.stdout.write('\r  %s%s' % ('. ' * n, '  ' * (3 - n)))
            _sys.stdout.flush()

        while time.time() - t0 < gone_for:          # first it has to go
            if self._find() is None:
                break
            dots()
            spin += 1
            time.sleep(0.5)
        else:
            _sys.stdout.write('\r' + ' ' * 12 + '\r')
            self.log('  -> success')
            return self._claim()

        t1 = time.time()
        while time.time() - t1 < back_in:           # then it has to return
            dev = self._find()
            if dev is not None:
                time.sleep(2.0)                     # let it finish enumerating
                _sys.stdout.write('\r' + ' ' * 12 + '\r')
                _sys.stdout.flush()
                self.dev = self._find() or dev
                self.log('  -> back after %.0f s', time.time() - t0)
                return self._claim() and self._settle(dots)
            dots()
            spin += 1
            time.sleep(0.5)
        _sys.stdout.write('\r' + ' ' * 12 + '\r')
        self.log('  -> it did not come back within %.0f s.', back_in)
        return False

    def _settle(self, dots=None, ready_in=60.0, extra=4.0):
        """Being back on the bus is not the same as being ready: the phone is
        still starting up and EFS2 can be busy behind that. Ask DIAG until it
        answers, then give it a little longer. -> True when it answers."""
        import sys as _sys
        d = Diag(self.ext, self.log)
        end = time.time() + ready_in
        n = 0
        while time.time() < end:
            d.drain(0.1)
            try:
                d.verno()
                break
            except (Refused, Silent, OSError):
                if dots:
                    dots()
                n += 1
                time.sleep(0.5)
        else:
            _sys.stdout.write('\r' + ' ' * 12 + '\r')
            self.log('  -> it came back but DIAG did not answer within %.0f s', ready_in)
            return False
        if dots:
            _sys.stdout.write('\r' + ' ' * 12 + '\r')
            _sys.stdout.flush()
        time.sleep(extra)
        return True

    def _claim(self):
        self.found = layout(self.dev, self.log,
                            (self.usb['intf'], self.usb['ep_out'], self.usb['ep_in']))
        if 'ext' not in self.found:
            self.log('!! no connection after the restart. Is USB still set to data transfer?')
            return False
        self.ext = Pipe(self.dev, self.log, 'ext', *self.found['ext'])
        self.ext.read(1.0, quiet=1.0, show_it=False)
        return True

    def close(self):
        if self.ext is not None:
            self.ext.close()


# ---------------------------------------------------------------- selftest
#
# The frames as they go on the wire, written out so that a later change to
# the framing cannot alter them without failing here. Needs no phone:
#   python3 w43s.py
PROVEN = {
    'step 1': (CHAIN_1C, '1c 05'),
    'step 2': (CHAIN_69, '69'),
    'step 4': (CHAIN_1C_SERIAL, '1c 02 08 08 05'),
}
PROVEN_8E = '7e 00 8e 65 6d 61 73 65 53 6e 65 70 4f 80 97 7e'
PROVEN_ACK = '7e 00 04 8e da cc 7e'      # what a match answers
MAKER_RESIDUE = 0x0F47                   # what the de-framer demands


def selftest():
    for name, (frame, hexed) in sorted(PROVEN.items()):
        assert frame.hex(' ') == hexed, '%s is %s, was %s' % (name, frame.hex(' '), hexed)

    f = maker_frame(MAKER_8E, MAKER_LOGIN)
    assert f.hex(' ') == PROVEN_8E, 'the log-in frame is %s' % f.hex(' ')
    assert len(f) == 16 and f[0] == 0x7E and f[-1] == 0x7E and f.count(0x7E) == 2
    #   the opening flag is split off by the collector, so what the de-framer
    #   measures is the 15 after it, and it CRCs the 14 before the closing one
    assert crc16(bytes(f[1:-1])) == MAKER_RESIDUE, 'residue 0x%04X' % crc16(bytes(f[1:-1]))
    assert MAKER_LOGIN[::-1] == b'OpenSesame' and len(MAKER_LOGIN) == 10

    #   step 4's five bytes against every test its three handlers apply
    c = CHAIN_1C_SERIAL
    assert all(b >> 4 == 0 for b in c[1:]), 'a high nibble breaks the accumulator'
    assert all(b % 2 == 0 for b in c[1:-1]), 'an odd payload byte ends the frame early'
    assert c[-1] & 1 and (c[-1] & 0xF) >> 1 in (2, 3), 'the mode byte'
    a, b = c[-3], c[-2]
    assert ((a & 0x0E) << 2) | ((b & 0x0F) >> 1) == 0x24, 'the trailing check'
    assert ((c[1] & 0x0F) >> 1) & 7 == 1, 'the decoded byte must ask for flag 0x10'

    #   the acknowledgement parses as a frame carrying [00][04][8E]
    ack = bytearray(bytes.fromhex(PROVEN_ACK.replace(' ', '')))
    bodies = split_frames(ack)
    assert bodies and bodies[0] == MAKER_ACK, 'the ack is %s' % bodies

    #   DIAG framing, and a partial frame must stay in the buffer
    assert hdlc(b'\x00') == bytes.fromhex('0078f07e')
    buf = bytearray(hdlc(b'\x00') + b'\x00\x78')
    assert split_frames(buf) == [b'\x00'] and bytes(buf) == b'\x00\x78'

    try:
        maker_frame(MAKER_8E, b'short')
    except ValueError:
        pass
    else:
        raise AssertionError('a wrong body length must be refused')
    #   a path refusal is a well-formed subsystem frame for the right
    #   subsystem, so it must not read as an answer
    want = fs_req(FS_OPENDIR, b'/brew\0')
    refusal = fs_req(FS_PATH_REFUSED) + b'\0' * 16
    assert len(refusal) == 20, len(refusal)
    assert match(refusal, want) == 'path', 'a refusal must not be read as the answer'
    assert match(fs_req(FS_OPENDIR) + b'\0' * 8, want) == 'answer'
    assert match(fs_req(FS_READDIR) + b'\0' * 8, want) == 'skip', 'wrong command'
    assert match(struct.pack('<BBH', SUBSYS, 0x0D, FS_OPENDIR), want) == 'skip', 'wrong subsys'
    assert match(bytes([0x13, want[0]]), want) == 'refused'
    assert match(bytes([DIAG_VERNO]), want) == 'skip'
    #   and a short answer must complain rather than kill a walk
    try:
        _un('<Ii7i', refusal, 4)
    except OSError:
        pass
    else:
        raise AssertionError('a short answer must raise')

    #   the two path rules
    assert wire(b'brew') == b'/brew' and wire(b'brew/mod') == b'/brew/mod'
    assert wire(b'/brew') == b'/brew', 'already absolute, left alone'
    assert wire(b'FILE015') == b'FILE015', 'everything else goes as it is'
    assert never_ask(b'nvm') and never_ask(b'nvm/anything')
    assert never_ask(b'$sys/ItemMan0.cnt') and never_ask(b'.efs_private')
    assert not never_ask(b'brew') and not never_ask(b'FILE015')
    #   silent on success; every check above raises on failure


if __name__ == '__main__':
    selftest()
