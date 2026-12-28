"""Linux real controlling PTY, with all helper IPC streams separate."""
import os
import select
import subprocess
import sys
import time
import unittest

CHILD = r"""
import sys
from types import SimpleNamespace
from pathlib import Path
from tools.project_result_reader import read_credential, ReaderError
try:
    value=read_credential(SimpleNamespace(provider="prompt"),"ledger",home=Path("/unused"))
    result="OK" if value=="github_pat_synthetic_only" else "WRONG"
except (ReaderError,KeyboardInterrupt,EOFError):
    result="STOP"
# Input to the credential prompt must not consume the helper IPC stream.
if sys.stdin.buffer.read()!=b"IPC fixture":
    result="IPC_CHANGED"
print(result)
"""


@unittest.skipUnless(sys.platform.startswith("linux"),"Linux controlling PTY")
class PromptPTY(unittest.TestCase):
    def test_real_pty_non_echo_success_eof_interrupt(self):
        import fcntl
        import pty
        import termios
        for inp,expected in ((b"github_pat_synthetic_only\n",b"OK\n"),
                             (b"\x04",b"STOP\n"),(b"\x03",b"STOP\n")):
            with self.subTest(expected=expected,input_type=len(inp)):
                master,slave=pty.openpty()
                original=termios.tcgetattr(slave)
                def setup():
                    os.setsid()
                    fcntl.ioctl(slave,termios.TIOCSCTTY,0)
                child=subprocess.Popen([sys.executable,"-B","-c",CHILD],
                   stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                   preexec_fn=setup,pass_fds=(slave,))
                transcript=b""
                try:
                    end=time.monotonic()+5
                    while b": " not in transcript and time.monotonic()<end:
                        if select.select([master],[],[],.1)[0]:
                            transcript+=os.read(master,4096)
                        if child.poll() is not None:break
                    self.assertIn(b"P10 ledger",transcript)
                    self.assertFalse(termios.tcgetattr(slave)[3]&termios.ECHO)
                    os.write(master,inp)
                    out,err=child.communicate(b"IPC fixture",timeout=5)
                    while select.select([master],[],[],.05)[0]:
                        transcript+=os.read(master,4096)
                    self.assertEqual(out,expected)
                    self.assertEqual(err,b"")
                    self.assertEqual(child.returncode,0)
                    self.assertNotIn(b"github_pat_synthetic_only",transcript+out+err)
                    self.assertEqual(termios.tcgetattr(slave),original)
                finally:
                    if child.poll() is None:
                        child.kill();child.communicate()
                    os.close(master);os.close(slave)

    def test_parent_restores_tty_after_helper_timeout(self):
        import fcntl
        import pty
        import termios
        master,slave=pty.openpty()
        old=termios.tcgetattr(slave)
        def setup():
            os.setsid()
            fcntl.ioctl(slave,termios.TIOCSCTTY,0)
        code=r"""
import subprocess,sys
from tools.project_result_client import preserve_controlling_tty
cmd=[sys.executable,"-B","-c",'from tools.project_result_reader import read_owner_tty; read_owner_tty("ledger")']
try:
    with preserve_controlling_tty():
        subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=3,check=False)
except subprocess.TimeoutExpired:
    print("SAFE_TIMEOUT")
"""
        p=subprocess.Popen([sys.executable,"-B","-c",code],stdin=subprocess.DEVNULL,
             stdout=subprocess.PIPE,stderr=subprocess.PIPE,preexec_fn=setup,pass_fds=(slave,))
        try:
            transcript=b""
            deadline=time.monotonic()+2.5
            while b": " not in transcript and time.monotonic()<deadline:
                if select.select([master],[],[],.1)[0]:transcript+=os.read(master,4096)
            self.assertIn(b"P10 ledger",transcript)
            self.assertFalse(termios.tcgetattr(slave)[3]&termios.ECHO)
            out,err=p.communicate(timeout=6)
            self.assertEqual((p.returncode,out,err),(0,b"SAFE_TIMEOUT\n",b""))
            self.assertEqual(termios.tcgetattr(slave),old)
        finally:
            if p.poll() is None:p.kill();p.communicate()
            os.close(master);os.close(slave)

    def test_without_controlling_tty_does_not_consume_ipc(self):
        p=subprocess.run([sys.executable,"-B","-c",CHILD],input=b"IPC fixture",
                         capture_output=True,start_new_session=True,timeout=5)
        self.assertEqual((p.returncode,p.stdout,p.stderr),(0,b"STOP\n",b""))

if __name__=="__main__":
    unittest.main()
