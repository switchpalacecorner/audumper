r"""W63SH -- the handset over USB, without Picsel.

The PC-link (interface 2) carries Sharp's AT parser. The unlock line sets the
maintenance flag (the handset's test flag, one byte in flash); with it set,
AT+XDIAG opens the SH Diag shell, and the shell's `assign dmi mdm` puts
Qualcomm DIAG on the modem port (interface 1). EFS2 is read over DIAG.

Session.close() always gives the modem port back and leaves the shell: the
handset saves its port map, and a shell left open makes the next start open
the port straight into it.
"""
import os
import struct
import time

from audlib import usbtty

HERE = os.path.dirname(os.path.abspath(__file__))

UNLOCK = b'AT+LTPMIMWBNYAXCJKWPSNYDKNYQZXANMNHYKQOEBZ\r'
XDIAG = b'AT+XDIAG\r'
ENTERED = b'Enter SH Diag mode.'
LEFT = b'Exit SH Diag mode.'
BUILD = b'S1270'                       # the firmware build these steps match

MDLM = (0x02, 0x0A)                    # class, subclass of the PC-link
MDM = (1, 0x02, 0x82)                  # modem data: intf, out, in

DIAG_ERR = {0x13: 'bad command', 0x14: 'bad parameter', 0x15: 'bad length',
            0x18: 'bad mode', 0x47: 'bad security mode'}
SUBSYS, FS = 0x4B, 0x13
FS_HELLO, FS_OPEN, FS_CLOSE, FS_READ = 0, 2, 3, 4
FS_OPENDIR, FS_READDIR, FS_CLOSEDIR = 0x0B, 0x0C, 0x0D
FS_RENAME, FS_STAT, FS_GET = 0x0E, 0x0F, 0x1B
READ_MAX = 0x400                       # the handset caps a read at this

FORBIDDEN = (b'.mif', b'.mod', b'.sig', b'.bar')    # names EFS2 refuses to read under brew
JOURNAL = os.path.join(HERE, '.pending_renames')    # outlives the run folder


# ---------------------------------------------------------------- logging
class Log:
    def __init__(self, path):
        self.f = open(path, 'w', encoding='utf-8')

    def __call__(self, fmt='', *a):
        line = (fmt % a) if a else fmt
        print(line)
        self.f.write(line + '\n')
        self.f.flush()

    def data(self, tag, b):
        if not b:
            self('  %s (nothing)', tag)
            return
        b = bytes(b)
        for i in range(0, len(b), 16):
            row = b[i:i + 16]
            self('  %s %04X  %-47s  %s', tag, i, row.hex(' '),
                 ''.join(chr(c) if 32 <= c < 127 else '.' for c in row))


def show(b):
    return b.decode('ascii', 'backslashreplace')


# -------------------------------------------------------------------- USB
def is_timeout(e):
    return getattr(e, 'errno', None) in (110, 60, 10060) or 'time' in str(e).lower()


def layout(dev, log, ext):
    """-> {'ext': (intf, out, in), 'mdm': .., 'acm': (intf, None, None)},
    found by interface class, never by position."""
    import usb.core
    import usb.util
    try:
        cfg = dev.get_active_configuration()
    except usb.core.USBError:
        dev.set_configuration()                 # nothing had configured it yet
        cfg = dev.get_active_configuration()
    found = {}
    log('%04X:%04X  configuration %d, %d interface(s)', dev.idVendor, dev.idProduct,
        cfg.bConfigurationValue, cfg.bNumInterfaces)
    for i in cfg:
        eps = []
        ep_out = ep_in = None
        for e in i:
            kind = ('ctrl', 'iso', 'bulk', 'int')[e.bmAttributes & 3]
            eps.append('%s 0x%02X' % (kind, e.bEndpointAddress))
            if kind == 'bulk':
                if usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN:
                    ep_in = e.bEndpointAddress
                else:
                    ep_out = e.bEndpointAddress
        log('  intf %d alt %d  %02X/%02X/%02X  %s', i.bInterfaceNumber, i.bAlternateSetting,
            i.bInterfaceClass, i.bInterfaceSubClass, i.bInterfaceProtocol, ', '.join(eps) or '-')
        cls = (i.bInterfaceClass, i.bInterfaceSubClass)
        if cls == MDLM and ep_out and ep_in:
            found['ext'] = (i.bInterfaceNumber, ep_out, ep_in)
        elif i.bInterfaceClass == 0x0A and ep_out and ep_in:
            found['mdm'] = (i.bInterfaceNumber, ep_out, ep_in)
        elif cls == (0x02, 0x02):
            found['acm'] = (i.bInterfaceNumber, None, None)
    for name, want in (('ext', ext), ('mdm', MDM)):
        got = found.get(name)
        if got is None:
            log('  MISMATCH: no %s interface (expected intf %d, 0x%02X/0x%02X)', name, *want)
        elif got != want:
            log('  MISMATCH: %s is intf %d 0x%02X/0x%02X, expected intf %d 0x%02X/0x%02X',
                name, *(got + want))
        else:
            log('  %s: intf %d, out 0x%02X, in 0x%02X', name, *got)
    return found


class Pipe:
    """One claimed interface and its bulk pair."""

    def __init__(self, dev, log, name, intf, ep_out, ep_in, also=()):
        import usb.util
        self.dev, self.log, self.name = dev, log, name
        self.intf, self.ep_out, self.ep_in = intf, ep_out, ep_in
        self.detached = []
        for n in (intf,) + tuple(also):
            try:
                if dev.is_kernel_driver_active(n):
                    dev.detach_kernel_driver(n)
                    self.detached.append(n)
                    log('  [%s] detached the kernel driver from intf %d', name, n)
            except Exception as e:                          # not on every platform
                log('  [%s] kernel-driver check on intf %d: %s', name, n, e)
        usb.util.claim_interface(dev, intf)

    def write(self, data):
        self.log.data('%s >' % self.name, data)
        self.dev.write(self.ep_out, data, timeout=2000)

    def read(self, seconds, quiet=0.4):
        """Everything that arrives within `seconds`, ending early once data
        has come and the line has then been quiet for `quiet`."""
        import usb.core
        buf, end, last = bytearray(), time.time() + seconds, None
        while time.time() < end:
            try:
                chunk = self.dev.read(self.ep_in, 4096, timeout=200)
                if len(chunk):
                    buf += bytes(chunk)
                    last = time.time()
            except usb.core.USBError as e:
                if not is_timeout(e):
                    self.log('  [%s] read error: %s', self.name, e)
                    break
            if last is not None and time.time() - last > quiet:
                break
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


# ------------------------------------------------------------------- DIAG
def crc16(data):
    """CRC-CCITT as DIAG uses it: reflected 0x8408, start 0xFFFF, inverted."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def hdlc(payload):
    body = payload + struct.pack('<H', crc16(payload))
    out = bytearray()
    for byte in body:
        if byte in (0x7D, 0x7E):
            out += bytes((0x7D, byte ^ 0x20))
        else:
            out.append(byte)
    out.append(0x7E)
    return bytes(out)


def split_frames(buf):
    """Consume the complete frames in buf -> their payloads with a good
    checksum. The unfinished tail stays in buf."""
    out = []
    while True:
        i = buf.find(b'\x7e')
        if i < 0:
            return out
        raw = bytes(buf[:i])
        del buf[:i + 1]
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
        if len(body) >= 3 and crc16(bytes(body[:-2])) == struct.unpack('<H', body[-2:])[0]:
            out.append(bytes(body[:-2]))


class Refused(Exception):
    """DIAG answered with an error frame."""

    def __init__(self, code):
        Exception.__init__(self, DIAG_ERR.get(code, 'error 0x%02X' % code))
        self.code = code


class Silent(Exception):
    """No answer."""

    def __str__(self):
        return 'no answer'


class Skip(Exception):
    """A refused file the rename route cannot take."""


def fs_req(code, body=b''):
    return struct.pack('<BBH', SUBSYS, FS, code) + body


class Diag:
    """Request and answer on the modem port, and the EFS2 requests."""

    def __init__(self, pipe):
        self.dev, self.ep_out, self.ep_in = pipe.dev, pipe.ep_out, pipe.ep_in
        self.buf = bytearray()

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
        frame quoting the request raises Refused, no answer Silent; log and
        event frames are dropped."""
        import usb.core
        self.dev.write(self.ep_out, hdlc(payload), timeout=3000)
        end = time.time() + seconds
        while time.time() < end:
            try:
                self.buf += bytes(self.dev.read(self.ep_in, 16384, timeout=500))
            except usb.core.USBError as e:
                if not is_timeout(e):
                    raise
                continue
            for body in split_frames(self.buf):
                if body[0] == payload[0]:
                    return body
                if body[0] in DIAG_ERR and body[1:2] == payload[:1]:
                    raise Refused(body[0])
        raise Silent()

    def hello(self):
        # six windows, three version words, feature bits; also closes what a
        # previous session left open
        return self.one(fs_req(FS_HELLO, struct.pack('<10I', *([0x100000] * 6 + [1, 1, 1, 0xFFFFFFFF]))))

    def listdir(self, path):
        """-> [(name, type, mode, size, mtime)]. Raises Refused / OSError."""
        r = self.one(fs_req(FS_OPENDIR, path + b'\0'))
        dirp, err = struct.unpack_from('<Ii', r, 4)
        if dirp == 0:
            raise OSError(err, 'opendir')
        out, seq = [], 1
        try:
            while True:
                r = self.one(fs_req(FS_READDIR, struct.pack('<Ii', dirp, seq)))
                _, _, err, typ, mode, size, _, mtime, _ = struct.unpack_from('<Ii7i', r, 4)
                name = r[0x28:].split(b'\0')[0]
                if err or not name:
                    break
                if name not in (b'.', b'..'):
                    out.append((name, typ, mode & 0xFFFFFFFF, size, mtime))
                seq += 1
        finally:
            try:
                self.one(fs_req(FS_CLOSEDIR, struct.pack('<I', dirp)))
            except (Refused, Silent):
                pass
        return out

    def exists(self, path):
        r = self.one(fs_req(FS_STAT, path + b'\0'))
        err = struct.unpack_from('<i', r, 4)[0]
        if err == 2:
            return False
        if err:
            raise OSError(err, 'stat')
        return True

    def fetch(self, path, dest):
        """Copy one file -> bytes written. Raises Refused / OSError."""
        r = self.one(fs_req(FS_OPEN, struct.pack('<ii', 0, 0) + path + b'\0'))
        fd, err = struct.unpack_from('<ii', r, 4)
        if fd < 0:
            raise OSError(err, 'open')
        n = 0
        try:
            with open(dest, 'wb') as f:
                while True:
                    r = self.one(fs_req(FS_READ, struct.pack('<iII', fd, READ_MAX, n)))
                    _, _, got, err = struct.unpack_from('<iIii', r, 4)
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
        """Copy an EFS2 item (neither file, directory nor link): up to 0x400
        bytes in one get-by-path request."""
        r = self.one(fs_req(FS_GET, struct.pack('<II', READ_MAX, len(path) + 1) + path + b'\0'))
        got, err = struct.unpack_from('<ii', r, 4)
        if got < 0:
            raise OSError(err, 'get')
        with open(dest, 'wb') as f:
            f.write(r[0x0C:0x0C + got])
        return got

    def rename(self, old, new):
        r = self.one(fs_req(FS_RENAME, old + b'\0' + new + b'\0'), 10.0)
        err = struct.unpack_from('<i', r, 4)[0]
        if err:
            raise OSError(err, 'rename')


def join(d, name):
    """No leading slash: the brew check refuses one."""
    d = d.strip(b'/')
    return d + b'/' + name if d else name


# ---------------------------------------------------------------- journal
def pending():
    """-> [(path, temporary name)] for files a broken run left renamed."""
    try:
        with open(JOURNAL, 'rb') as f:
            return [tuple(line.split(b'\t')) for line in f.read().split(b'\n') if b'\t' in line]
    except FileNotFoundError:
        return []


def _journal(pairs):
    with open(JOURNAL, 'wb') as f:
        f.write(b''.join(a + b'\t' + b + b'\n' for a, b in pairs))
        f.flush()
        os.fsync(f.fileno())


# -------------------------------------------------------------- EFS2 copy
class Copy:
    """Copies EFS2 trees into `out`, keeping every entry that was not copied."""

    def __init__(self, diag, log, out):
        self.diag, self.log = diag, log
        self.out = os.fsencode(out)
        self.failed = {}                # shown path -> why; the last pass's verdict holds

    def fail(self, path, why):
        self.failed[path] = why
        self.log('  %-60s  %s', path, why)

    def not_copied(self):
        """-> [(path, why)] still missing at the end. Directories always
        count: get creates every directory it lists, refused ones included."""
        return [(p, why) for p, why in self.failed.items()
                if p.endswith('/') or not os.path.exists(os.path.join(self.out, os.fsencode(p)))]

    def restore(self):
        """Put back what a broken run left renamed. -> True when nothing is left."""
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

    def walk(self, top):
        """Yield (path, type, mode, size, mtime) for everything under top."""
        todo = [top]
        while todo:
            d = todo.pop()
            try:
                entries = self.diag.listdir(d)
            except Refused as e:
                self.fail(show(d) + '/', 'REFUSED (%s)' % e)
                continue
            except OSError as e:
                self.fail(show(d) + '/', 'errno %d on %s' % (e.errno, e.strerror))
                continue
            for name, typ, mode, size, mtime in sorted(entries):
                p = join(d, name)
                yield p, typ, mode, size, mtime
                if typ == 1:
                    todo.append(p)

    def renamed(self, path, dest):
        """Rename a file refused by its name, copy it, rename it back. The
        pair is journalled on the host before the rename."""
        d, _, name = path.rpartition(b'/')
        if any(x in d for x in FORBIDDEN):
            raise Skip('its directory name has a refused extension')
        tmp = join(d, name.replace(b'.', b'_') + b'__dgr')
        if self.diag.exists(tmp):                   # rename would replace it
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
                self.log('  !! %s was NOT renamed back from %s: %s', show(path), show(tmp), e)
                raise

    def get(self, top, rename=False):
        """Copy the tree under top (b'/' or a path without the slash). With
        rename, files refused by their name are copied by way of renamed().
        A file already copied at its full size is skipped. -> exit code."""
        self.diag.hello()
        os.makedirs(self.out, exist_ok=True)
        if pending():
            self.log('a previous run left renamed files. restoring...')
            if not self.restore():
                self.log('not continuing while files are out of place.')
                return 1
        ok = nbytes = bad = 0
        for p, typ, mode, size, mtime in self.walk(top):
            dest = os.path.join(self.out, p)
            if typ == 1:
                os.makedirs(dest, exist_ok=True)
                continue
            if typ == 2:
                self.fail(show(p), 'a link')
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if os.path.exists(dest) and os.path.getsize(dest) == size:
                ok += 1
                continue
            try:
                n = self.diag.fetch(p, dest) if typ == 0 else self.diag.getitem(p, dest)
                self.log('  %-60s  %d bytes', show(p), n)
                ok += 1
                nbytes += n
            except Refused as e:
                if os.path.exists(dest):
                    os.remove(dest)
                name = p.rpartition(b'/')[2]
                if not (rename and typ == 0 and any(x in name for x in FORBIDDEN)):
                    self.fail(show(p), 'REFUSED (%s)' % e)
                    bad += 1
                    continue
                try:
                    n = self.renamed(p, dest)
                    self.log('  %-60s  %d bytes  (renamed, copied, renamed back)', show(p), n)
                    ok += 1
                    nbytes += n
                except Refused as e2:
                    self.fail(show(p), 'REFUSED, also when renamed (%s)' % e2)
                    bad += 1
                except Skip as e2:
                    self.fail(show(p), 'skipped: %s' % e2)
                    bad += 1
                except OSError as e2:
                    self.fail(show(p), 'errno %d on %s' % (e2.errno, e2.strerror))
                    bad += 1
                except Silent:
                    self.fail(show(p), 'no answer; stopping')
                    return 1
                if pending():
                    self.log('stopping: a file is still under its temporary name.')
                    return 1
            except OSError as e:
                self.fail(show(p), 'errno %d on %s' % (e.errno, e.strerror))
                bad += 1
            except Silent:
                self.fail(show(p), 'no answer; stopping')
                return 1
        self.log('%d file(s) present, %d bytes copied this pass, %d not readable',
                 ok, nbytes, bad)
        return 0


# ---------------------------------------------------------------- session
class Session(object):
    """The PC-link, the shell and DIAG, in order, with the way out always taken."""

    def __init__(self, mod, outdir, name):
        self.usb = usbtty.spec(mod['usb'])
        self.outdir, self.name = outdir, name
        self.log = self.dev = self.found = self.ext = self.mdm = None
        self.in_shell = self.moved = False
        self.rc = 1

    def open(self, prompt, need):
        """-> True with the PC-link claimed. On False, self.rc says why."""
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
            print('!! %s not found on USB. The phone must be on, at the standby'
                  % usbtty.ids(self.usb))
            print('   screen, with the cable in. Nothing was sent.')
            self.rc = 2
            return False

        os.makedirs(self.outdir, exist_ok=True)
        self.log = Log(os.path.join(self.outdir, '%s.log' % self.name))
        self.found = layout(self.dev, self.log,
                            (self.usb['intf'], self.usb['ep_out'], self.usb['ep_in']))
        missing = [n for n in need if n not in self.found]
        if missing:
            self.log('!! no %s interface: nothing was sent.', ' or '.join(missing))
            return False
        self.ext = Pipe(self.dev, self.log, 'ext', *self.found['ext'])
        self.ext.read(2.0, quiet=2.0)           # whatever the PC-link had queued
        return True

    def shell(self, line, seconds=3.0):
        self.log()
        self.log('shell: %s', line)
        self.ext.write(line.encode('ascii') + b'\r')
        got = self.ext.read(seconds)
        if b'NOT READY' in got:
            self.log('  -> NOT READY: SH Diag failed to respond.')
        if b'No such command' in got:
            self.log('  -> invalid shell command.')
        return got

    def set_flag(self):
        """The unlock line, then AT+XDIAG. OK comes back even when the write
        failed, so the shell opening is the proof."""
        log = self.log
        log()
        log('unlock line  (sets the maintenance flag in flash)')
        self.ext.write(UNLOCK)
        if b'OK' not in self.ext.read(4.0):
            log('  -> no OK: the line was not taken. Nothing else was sent.')
            return False
        log()
        log('AT+XDIAG')
        self.ext.write(XDIAG)
        got = self.ext.read(3.0)
        if ENTERED in got:
            log('  -> shell open, test flag set.')
        elif b'XDIAG' in got or b'AT' in got:
            log('  -> test flag failed to set.')
        elif got:
            log('  -> unknown response.')
        else:
            log('  -> no EXT response.')
        self.in_shell = ENTERED in got
        if not self.in_shell:
            log('!! the shell did not open: nothing else was sent.')
            return False
        if BUILD not in self.shell('ver'):
            log('  note: this is not build %s; continuing, and any refusal is listed.',
                BUILD.decode())
        return True

    def diag(self):
        """-> a Diag on the modem port, or None."""
        log = self.log
        if b'= 0: dmi' not in self.shell('showmap').split(b'mdm')[-1]:
            if b'OK' not in self.shell('assign dmi mdm', 5.0):
                log('  -> assign did not answer OK; nothing was moved.')
                return None
        self.moved = True
        acm = self.found.get('acm', (None,))[0]
        self.mdm = Pipe(self.dev, log, 'mdm', *self.found['mdm'],
                        also=(acm,) if acm is not None else ())
        d = Diag(self.mdm)
        d.drain(0.5)
        try:
            d.one(b'\x00')
        except (Refused, Silent):
            log('!! DIAG does not answer on the modem port.')
            return None
        log()
        return d

    def close(self):
        log = self.log
        if log is None:
            return
        if self.mdm is not None:
            self.mdm.close()
        try:
            if self.moved and b'OK' not in self.shell('assign data mdm', 5.0):
                log('  !! the modem port was NOT given back. Run the command again')
            if self.in_shell and LEFT not in self.shell('exit'):
                log('  !! the shell did not confirm exit. the next start may open the port')
                log('     in the shell. Run the command again.')
        except Exception as e:
            log('  !! could not restore the port map or send exit: %s', e)
            log('     Run the command again.')
        if self.ext is not None:
            self.ext.close()
        log()
        log('log: %s', os.path.join(self.outdir, '%s.log' % self.name))
