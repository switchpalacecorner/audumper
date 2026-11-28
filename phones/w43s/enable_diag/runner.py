r"""W43S enable_diag -- the chain, the log-in, and the stored setting.

Run once per handset. Afterwards dump_fs needs none of this.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import w43s                                                         # noqa: E402

PROMPT = ("Writes an NV item to enable a maintenance flag for DIAG.\n"
          "Not necessary, dump_fs will also do this first if the flag hasn't been set yet\n"
          "Leave the phone on the standby screen, and press\n"
          "Enter to proceed.")


def run(desc, outdir, mod):
    s = w43s.Session(mod, outdir, 'enable_diag')
    already = stored = False
    try:
        if not s.open(PROMPT):
            return s.rc

        #   it may be stored already, in which case the chain is pointless and
        #   would cost a restart for nothing
        diag = s.diag(quiet=True)
        if diag is not None:
            already = True
            stored = s.persist(diag)
            return 0 if stored else 1

        if not s.chain():
            return 1
        diag = s.diag()
        if diag is None:
            return 1
        stored = s.persist(diag)
        return 0 if stored else 1
    except KeyboardInterrupt:
        sys.stdout.write('\n')
        if s.log:
            s.log('interrupted')
        return 130
    except Exception as e:
        if s.log:
            s.log('!! %s: %s', type(e).__name__, e)
        return 1
    finally:
        s.close()
        if s.log:
            print()
            print('=' * 68)
            #   one line for both cases: the restart the chain causes is
            #   already warned about in the prompt the operator accepted
            if stored:
                print('  DIAG enabled.')
            else:
                print('  !! Setting change failed, see logs')
            print('=' * 68)
