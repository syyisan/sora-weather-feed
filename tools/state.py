"""風の積み上げを、リポジトリの専用の枝 wind-state に残す。

GitHub Pages は置き換え式で、404 や古いキャッシュもあるので、続きの元は git にも持つ。
枝は毎回1コミットに置き換える(履歴を増やさない)。

    python3 tools/state.py save wind.json
"""

import os
import subprocess
import sys

import wind

BRANCH = "wind-state"
FILE = "wind.json"
REF = "refs/heads/" + BRANCH
IDENTITY = ("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com")


class GitError(RuntimeError):
    pass


def _git(cwd, *args, data=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0",
               GIT_AUTHOR_NAME=IDENTITY[0], GIT_AUTHOR_EMAIL=IDENTITY[1],
               GIT_COMMITTER_NAME=IDENTITY[0], GIT_COMMITTER_EMAIL=IDENTITY[1])
    return subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd, input=data,
                          capture_output=True, timeout=60, env=env)


def _ok(cwd, *args, data=None):
    r = _git(cwd, *args, data=data)
    if r.returncode:
        raise GitError("git %s: %s" % (args[0], r.stderr.decode("utf-8", "replace").strip()))
    return r.stdout.decode("utf-8", "replace").strip()


def load(remote="origin", cwd="."):
    """(status, raw)。status は "found" / "absent"(枝が確かに無い)/ "error"。"""
    try:
        r = _git(cwd, "ls-remote", "--exit-code", remote, REF)
        if r.returncode == 2:
            return "absent", None
        if r.returncode:
            return "error", None
        _ok(cwd, "fetch", "--quiet", "--depth=1", "--no-tags", remote, REF)
        r = _git(cwd, "show", "FETCH_HEAD:" + FILE)
        return ("found", r.stdout) if r.returncode == 0 else ("error", None)
    except (OSError, subprocess.SubprocessError, GitError):
        return "error", None


def save(path, remote="origin", cwd="."):
    """"saved" か "older"(枝の方が新しいので触らない)。失敗は例外。"""
    with open(path, "rb") as f:
        raw = f.read()
    new = wind.parse(raw)  # こわれた物は残さない

    r = _git(cwd, "ls-remote", "--exit-code", remote, REF)
    if r.returncode not in (0, 2):
        raise GitError("枝を確かめられません")
    old_sha = r.stdout.decode().split()[0] if r.returncode == 0 else ""
    if old_sha:
        status, old_raw = load(remote, cwd)
        if status != "found":
            raise GitError("前の状態を読めないので、上書きしません")
        try:
            old = wind.parse(old_raw)
        except wind.Invalid:
            old = None  # こわれた状態は置き換える
        # 古い実行のやり直しで、状態が巻き戻らないようにする
        if old and (old["gen"], old["made"]) >= (new["gen"], new["made"]):
            return "older"

    blob = _ok(cwd, "hash-object", "-w", "--stdin", data=raw)
    tree = _ok(cwd, "mktree", data=("100644 blob %s\t%s\n" % (blob, FILE)).encode())
    commit = _ok(cwd, "commit-tree", tree, "-m", "風の積み上げの状態")
    # 読んだ後に他の実行が書いていたら、断られる
    _ok(cwd, "push", "--quiet", "--force-with-lease=%s:%s" % (REF, old_sha), remote,
        "%s:%s" % (commit, REF))
    return "saved"


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "save":
        sys.exit("使い方: state.py save wind.json")
    print(save(sys.argv[2]))
