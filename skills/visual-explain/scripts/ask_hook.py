#!/usr/bin/env python3
"""setup.sh が Claude Code の settings.json と Codex の hooks.json に登録するフック。OpenCode では plugin が呼ぶ。

  python3 -I ask_hook.py [--agent claude|codex] [--session-start]   （--agent の既定は claude。Claude Code と Codex のフック）
  python3 -I ask_hook.py --agent opencode   （標準入力から JSON で質問を受け取り、答えを JSON で返す）

  質問のツール（Claude Code は AskUserQuestion、Codex は request_user_input）: 質問を常駐の配信サーバーに登録して
    資料のページに出し、ページで選ばれた答えを元のセッションに返す。
    Claude Code では PermissionRequest の hook として動く。hook はターミナルの選択画面と並んで動き、先に答えた方が使われる
    （ターミナルで答えると、Claude Code が hook を止める）。Orca の chat UI は答えを番号のキー入力でターミナルに送るので、
    選択画面が開いている必要がある。答えは AskUserQuestion の答え（decision の updatedInput）として返す。
    前の版の登録（PreToolUse）から呼ばれたときは、PreToolUse の形で返す（待つ間、選択画面は出ない）。
    Codex では PreToolUse の hook として、ツールの直前に動く（待つ間、選択画面は出ない）。ツールの結果を差し替える手段が
    無いので、拒否（deny）の理由の文として答えを届ける。
    OpenCode では plugin（<スキル>/opencode/plugin.js）が question ツールの実行を差し替えてこのフックを呼ぶ。
    標準入力に {"session_id", "cwd", "questions"} を渡すと、{"answers": [[...]]} か、ページに出せなかったことを
    表す {"fallback": true} を返す（true なら plugin がいつもどおりターミナルの質問画面を出す）。
    既定（auto）では、受け箱を一度でも開いたことがあれば常にページで待ち（always）、無ければ受け箱か質問の資料を
    ブラウザで開いているときだけページに出す（open。開いていなければすぐ終える）。off なら何もしない。
    Orca の端末で動いていれば（auto・always のとき）、質問の資料を Orca のブラウザで開いて前面に出す。その端末から前に
    開いた受け箱か質問の資料が残っていれば、新しく開かずにそれを前面に出す（そのページが新しい質問の資料へ移る）。
    ask-config --orca-split off で止める。
    設定は serve.py ask-config で変える。
  セッションの開始（--session-start）: 使う設定なら、常駐の配信サーバーが動いていなければ起動する（待たない）。

何も返さずに終えると、ターミナルの選択画面で答える（使わない設定・ページを見ている人がいない・登録できない・
「ターミナルで答える」・待つ時間切れ）。待つ間は 1 秒おきに配信サーバーに問い合わせ、配信サーバーはその間を
「エージェントが待っている」とみなす（フックが止められたら、ページから答えを送れなくなる）。
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
ASK_TOOLS = {"claude": "AskUserQuestion", "codex": "request_user_input", "opencode": "question"}
ACCOUNT_ENV = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "opencode": "OPENCODE_CONFIG_DIR"}


def state_home():
    """設定と記録の置き場所（serve.ask_home と同じ。使わない設定ならすぐ終えるよう、serve を読み込まずに求める）。"""
    for name in ("VISUAL_EXPLAIN_HOME", "VISUAL_EXPLAIN_ASK_HOME"):
        if os.environ.get(name):
            return os.environ[name]
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "visual-explain")


def config_path():
    return os.path.join(state_home(), "ask.json")


def orca_cli():
    """Orca の端末で動いているときの orca の実行ファイル。Orca の外（PATH に orca があっても）では None。"""
    bindir = os.environ.get("ORCA_CLI_BIN_DIR")
    cli = os.path.join(bindir or "", "orca")
    return cli if bindir and os.environ.get("ORCA_WORKTREE_ID") and os.path.isfile(cli) else None


def orca_mark(unread):
    """Orca の端末で動いているときだけ、このワークツリーに Orca のサイドバーの未読の印を付ける（外す）。
    Orca が無い環境では何もしない。待たずに戻る。"""
    cli = orca_cli()
    if not cli:
        return
    try:
        subprocess.Popen([cli, "worktree", "set", "--worktree", "id:" + os.environ["ORCA_WORKTREE_ID"],
                          "--unread" if unread else "--read", "--json"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def orca_split_wanted(conf):
    """質問が来たら、Orca のブラウザで資料を開くか。Orca の端末（chat UI ではなく）で動いていて、使い方が
    auto か always（open は「開いているときだけ」の指定なので、こちらから開かない）、ask-config --orca-split off でないとき。"""
    return (conf.get("orca_split") != "off" and conf.get("mode") in ("auto", "always")
            and bool(os.environ.get("ORCA_TERMINAL_HANDLE")) and orca_cli() is not None)


def url_origin(url):
    """URL の (スキーム, ホスト, ポート)。既定のポートは数字で補う。読めなければ None。"""
    try:
        p = urlsplit(url)
        return (p.scheme.lower(), (p.hostname or "").lower(), p.port or {"http": 80, "https": 443}.get(p.scheme.lower()))
    except ValueError:
        return None


def orca_run(cli, args, timeout=15):
    """orca を --json で実行し、成功なら result を、失敗なら None と理由を返す。"""
    try:
        out = subprocess.run([cli] + args + ["--json"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)
    try:
        data = json.loads(out.stdout or "{}")
    except ValueError:
        data = {}
    if out.returncode != 0 or not isinstance(data, dict) or data.get("ok") is False:
        error = data.get("error") if isinstance(data, dict) else None
        return None, (error.get("message") if isinstance(error, dict) else None) or (out.stderr or "").strip()[:200]
    return (data.get("result") if isinstance(data.get("result"), dict) else {}), None


def orca_show(home, conf, url, log):
    """Orca のブラウザで質問の資料を開いて、前面に出す（Orca のブラウザは、資料を手元の Client の画面で描く）。この端末から
    前に開いた受け箱の配信サーバーのページ（受け箱か質問の資料）が残っていれば、新しく開かずにそれを前面に出す（その
    ページが新しい質問の資料へ自分で移る）。ほかのタブ・ページには触れない。
    右に分割する指定（--split right）も付けるが、Orca 1.4.295 の Client → Serve 構成ではランタイムが使わず、端末と同じ
    タブの並びの裏に開く。そのため --focus で前面に出す。"""
    import serve
    try:
        # 同じ端末から同時に質問が来ても、確かめてから開くまでを 1 つずつにして、2 つ開かない
        with open(os.path.join(home, "orca-split.lock"), "a") as lock:
            if serve.fcntl:
                serve.fcntl.flock(lock.fileno(), serve.fcntl.LOCK_EX)
            orca_open_once(home, conf, url, log)
    except OSError as e:
        log("Orca のブラウザで資料を開けなかった: %s" % e)


def read_orca_pages(home):
    """端末ごとに、その端末から開いたページ。{端末の handle: {"page": browserPageId, "worktree": ワークツリーの ID}}"""
    try:
        with open(os.path.join(home, "orca-split.json"), encoding="utf-8") as f:
            pages = json.load(f)
    except (OSError, ValueError):
        return {}
    return {h: p for h, p in pages.items() if isinstance(p, dict)} if isinstance(pages, dict) else {}


def write_orca_pages(home, pages):
    path = os.path.join(home, "orca-split.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(pages, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)


def orca_open_once(home, conf, url, log):
    """同じワークツリーでも、別の端末（別のタブ）から開いたページや、手で開いたページは、どこにあるか分からないので
    数えない。この端末から開いたページだけを、端末ごとに覚えて数える。"""
    import serve
    cli = orca_cli()
    handle = os.environ["ORCA_TERMINAL_HANDLE"]
    worktree_id = os.environ["ORCA_WORKTREE_ID"]
    worktree = "id:" + worktree_id
    mine = {url_origin(conf["public_url"]), url_origin(serve.ask_base_url(conf))} - {None}
    listed, error = orca_run(cli, ["tab", "list", "--worktree", worktree])
    if listed is None:
        log("Orca のブラウザのタブを確かめられなかったため、資料を開かない: %s" % error)
        return
    tabs = {str(t.get("browserPageId")): t for t in listed.get("tabs") or [] if isinstance(t, dict)}
    # このワークツリーで閉じたページの分は忘れる
    pages = {h: p for h, p in read_orca_pages(home).items() if p.get("worktree") != worktree_id or p.get("page") in tabs}
    beside = tabs.get(str((pages.get(handle) or {}).get("page")))
    # Orca を起動し直した後で、まだ読み込んでいないタブと、ほかのサイトへ移ったタブは、新しい質問の資料へ移らない
    if beside and beside.get("loaded") is not False and url_origin(str(beside.get("url") or "")) in mine:
        # 答えた後に端末へ戻ると、ページは端末の裏に回っている。新しく開かずに前面に出す
        switched, error = orca_run(cli, ["tab", "switch", "--page", str(beside.get("browserPageId")), "--focus",
                                         "--worktree", worktree])
        if switched is not None:
            log("この端末から開いた受け箱のページを前面に出した（タブ %s）" % beside.get("browserPageId"))
            write_orca_pages(home, pages)
            return
        log("この端末から開いた受け箱のページを前面に出せなかったため、新しく開く: %s" % error)
    page = "%s%s?k=%s" % (conf["public_url"], url, quote(conf["token"]))  # 合言葉付きで開き、そのタブで答えられるようにする
    made, error = orca_run(cli, ["tab", "create", "--url", page, "--split", "right", "--focus", "--worktree", worktree])
    if made is None:
        log("Orca のブラウザで資料を開けなかった: %s" % error)
    else:
        log("Orca のブラウザで資料を開いて前面に出した（タブ %s）" % made.get("browserPageId"))
        if made.get("browserPageId"):
            pages[handle] = {"page": str(made["browserPageId"]), "worktree": worktree_id}
    write_orca_pages(home, pages)


def configured_mode():
    """設定ファイルだけを見た使い方（配信サーバーのコードを読み込む前に、使わない設定ならすぐ終えるため）。"""
    try:
        with open(config_path(), encoding="utf-8") as f:
            raw = json.load(f)
    except OSError:
        return "auto"
    except ValueError:
        return "off"
    if not isinstance(raw, dict):
        return "off"
    if raw.get("mode") in ("auto", "open", "always", "off"):
        return raw["mode"]
    if "enabled" in raw:
        return "always" if raw["enabled"] else "off"
    return "auto"


def hook_agent(argv):
    for a in argv:
        if a in ASK_TOOLS:
            return a
    return "claude"


def opencode_questions(inp):
    """OpenCode の question ツールの質問を、配信サーバー（AskUserQuestion の形）に合わせる。"""
    out = []
    for q in inp.get("questions") or []:
        if not isinstance(q, dict):
            return None
        out.append({"question": q.get("question"), "header": q.get("header") or "",
                    "multiSelect": q.get("multiple") is True,
                    "options": [{"label": o.get("label"), "description": o.get("description") or ""}
                                for o in q.get("options") or [] if isinstance(o, dict)]})
    return out


def codex_questions(inp):
    """request_user_input の質問を AskUserQuestion の形にする（複数選択とプレビューは無い）。id は答えの対応付けに残す。"""
    out = []
    for q in inp.get("questions") or []:
        if not isinstance(q, dict):
            return None
        out.append({"question": q.get("question"), "header": q.get("header") or "", "multiSelect": False,
                    "options": [{"label": o.get("label"), "description": o.get("description") or ""}
                                for o in q.get("options") or [] if isinstance(o, dict)], "_id": q.get("id")})
    return out


def session_start(agent):
    sys.path.insert(0, HERE)
    import serve
    home = serve.ask_home()
    conf = serve.load_ask_config(home, create=True)
    try:
        # 別のセッションが起動しているところなら待たない。自分で起動するときも、待ち受けを始めるまでの数秒だけ
        running = serve.ensure_ask_server(home, conf, wait=5, blocking=False)
    except OSError:
        running = False
    if agent == "codex":
        return 0  # Codex では SessionStart の hook の標準出力がモデルの文脈に入るので、何も出さない
    if serve.ask_effective_mode(conf) == "always":
        # 質問をページで待つ人にだけ、受け箱の URL をターミナルに出す（待っている間はフックから何も出せないため。
        # systemMessage は開発者にだけ見え、会話の文脈には入らない）
        inbox = "%s/__qa/inbox?k=%s" % (conf["public_url"], conf["token"])
        text = ("visual-explain: AskUserQuestion の質問は資料のページでも答えられます。受け箱: %s" % inbox if running else
                "visual-explain: 受け箱の配信サーバーを起動できませんでした（ask-config で確かめる）。質問はターミナルで答えます")
        print(json.dumps({"systemMessage": text}))
    return 0


def logger(home):
    """待つ間の出来事を記録する（ターミナルに出せないため）。書けなくても止めない。"""
    def log(msg):
        try:
            with open(os.path.join(home, "ask-hook.log"), "a", encoding="utf-8") as f:
                f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        except OSError:
            pass
    return log


def register_ask(home, conf, mode, body, log, show=False):
    """質問を配信サーバーに登録する。ページに出せないときは None（いつもどおりターミナルに任せる）。
    show（Orca のブラウザで資料を開く）なら、ページを開いている人がいなくても登録する。"""
    import serve
    try:
        if mode == "open" and not show:
            # 受け箱か質問の資料を開いている人がいるときだけページに出す。いなければすぐターミナルに任せる
            ping = serve.ask_ping(conf)
            if not ping or not ping.get("viewers"):
                return None
        elif not serve.ensure_ask_server(home, conf):
            log("配信サーバーを起動できなかった（%s を見る）" % os.path.join(home, "ask-server.log"))
            return None
        status, reg = serve.ask_request(conf, "POST", "/__qa/ask", body)
    except (OSError, ValueError) as e:
        log("質問を登録できなかった: %s" % e)
        return None
    if status != 201:
        log("質問を登録できなかった（%s）: %s" % (status, reg.get("error")))
        return None
    return reg


def page_ask(home, conf, mode, questions, extra, answered, log):
    """質問をページに出して答えを待つ。答えが返れば answered(view, url) を呼んで True。ページに出せない・
    「ターミナルで答える」・時間切れなら False（呼び出した側が、いつもどおりターミナルに任せる）。"""
    import serve
    body = {"questions": questions, "wait": conf["wait"], "build": conf["build"]}
    body.update(extra)
    show = orca_split_wanted(conf)
    reg = register_ask(home, conf, mode, body, log, show)
    if reg is None:
        return False
    doc, url = reg["doc"], "%s%s" % (conf["public_url"], reg["url"])
    closed = []

    def close(reason):
        """締め切る。締め切る直前に答えが届いていれば、その状態（answered）が返る。"""
        if closed:
            return {}
        closed.append(reason)
        try:
            status, view = serve.ask_request(conf, "POST", "/__qa/ask-close", {"doc": doc, "reason": reason}, timeout=3)
            return view if status == 200 else {}
        except OSError:
            return {}

    def moved():
        # 待つ間に ask-config で無効にした・待ち受け先を変えた。古い設定で配信サーバーを起動し直さない
        now_conf = serve.load_ask_config(home)
        return now_conf["mode"] == "off" or any(now_conf.get(k) != conf.get(k)
                                                for k in ("port", "bind", "token", "root"))

    def finish(view):
        log("ページで答えた: %s" % doc)
        orca_mark(False)  # 答えたので、付けた未読の印を外す
        answered(view, url)
        return True

    def stopped(signum, frame):
        # ターミナルで止められた。ページから答えを送れないよう、締め切ってから終わる
        close("terminal")
        os._exit(0)

    for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", None)):
        if sig is not None:
            signal.signal(sig, stopped)
    log("質問をページに出した: %s" % url)
    orca_mark(True)  # Orca の端末なら、質問したワークツリーに未読の印を付ける
    if show:
        # 開くのを待たずに、答えを待ち始める（Orca が応えなくても、待つ間の問い合わせを止めない）
        threading.Thread(target=orca_show, args=(home, conf, quote(reg["url"]), log), daemon=True).start()
    path = "/__qa/ask-status?doc=" + quote(doc)
    deadline = time.time() + int(conf["wait"])
    misses, seen_viewer = 0, time.time()
    while time.time() < deadline:
        try:
            status, view = serve.ask_request(conf, "GET", path, timeout=5)
            misses = 0
        except OSError:
            misses += 1
            if misses % 10 == 0:  # 配信サーバーが止まった。設定が同じなら起動し直して待ち続ける
                if moved():
                    log("待つ間に設定が変わったため、ターミナルで答える: %s" % doc)
                    return False
                serve.ensure_ask_server(home, conf)
            time.sleep(1)
            continue
        if status in (401, 404):
            return False  # 合言葉が変わった、または質問の資料が無くなった
        state = view.get("status") if status == 200 else None
        if state == "answered":
            return finish(view)
        if state == "expired":
            view = close("expired")  # 資料作りを止める。直前に答えが届いていればそれを返す
            return finish(view) if view.get("status") == "answered" else False
        if state == "terminal":
            return False
        if view.get("viewers"):
            seen_viewer = time.time()
        elif mode == "open" and time.time() - seen_viewer > float(conf.get("viewer_grace") or serve.VIEWER_GRACE):
            # ページを閉じた。誰も見ていないページで待ち続けず、ターミナルで答えてもらう
            view = close("terminal")
            log("ページを見ている人がいなくなったため、ターミナルで答える: %s" % doc)
            return finish(view) if view.get("status") == "answered" else False
        time.sleep(1)
    view = close("expired")
    return finish(view) if view.get("status") == "answered" else False


def opencode_answers(view, questions):
    """OpenCode の question ツールの結果（質問ごとの配列）。ページで選ばれた選択肢と、書き足された文を入れる。"""
    selected = view.get("selections") if isinstance(view.get("selections"), dict) else {}
    plain = view.get("answers") if isinstance(view.get("answers"), dict) else {}
    notes = view.get("annotations") if isinstance(view.get("annotations"), dict) else {}
    stored = [q.get("question") for q in view.get("questions") or []]
    out = []
    for i, q in enumerate(questions):
        key = stored[i] if i < len(stored) else q.get("question")
        chosen = selected.get(key)
        if not isinstance(chosen, list):
            chosen = [plain[key]] if plain.get(key) else []
        note = notes.get(key)
        note = note.get("notes") if isinstance(note, dict) else None
        if note:
            chosen = list(chosen) + ["user_note: %s" % note]
        out.append([str(v) for v in chosen])
    return out


def answered_codex(view, stored, questions, url):
    """Codex の request_user_input の結果と同じ形の答えを、拒否の理由の文に入れて返す。
    モデルには「Tool call blocked by PreToolUse hook: <理由>」として届く。"""
    result = {}
    for q, key in zip(questions, stored):
        picked = (view.get("answers") or {}).get(key)
        if picked is None:
            continue
        values = [picked]
        note = ((view.get("annotations") or {}).get(key) or {}).get("notes")
        if note:
            values.append("user_note: %s" % note)
        result[q["_id"]] = {"answers": values}
    reason = ("ユーザーは資料のページでこの質問に答えた。ツールは実行していないが、これが回答である。"
              "同じ質問をし直さず、この回答で作業を続けること。資料: %s\n%s"
              % (url, json.dumps({"answers": result}, ensure_ascii=False)))
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason},
                      "systemMessage": "visual-explain: 資料のページで答えました: %s" % url}, ensure_ascii=False))
    return 0


def main():
    mode = configured_mode()
    # 使わない設定・配信サーバーが動かす子のエージェント（資料作り・質問欄の回答）の中では何もしない
    if mode == "off" or os.environ.get("VISUAL_EXPLAIN_ASK_CHILD"):
        return 0
    agent = hook_agent(sys.argv[1:])
    if "--session-start" in sys.argv[1:]:
        return session_start(agent)
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    inp = data.get("tool_input") if isinstance(data, dict) else None
    if data.get("tool_name") != ASK_TOOLS[agent] or not isinstance(inp, dict) or inp.get("answers"):
        return 0
    questions = codex_questions(inp) if agent == "codex" else inp.get("questions")
    if questions is None:
        return 0
    # PermissionRequest の hook なら、待つ間もターミナルに選択画面が出ている（前の版の登録の PreToolUse では出ない）
    dialog = agent == "claude" and data.get("hook_event_name") == "PermissionRequest"
    sys.path.insert(0, HERE)
    import serve

    home = serve.ask_home()
    conf = serve.load_ask_config(home)
    if not conf.get("token"):
        return 0  # まだ一度も配信サーバーを起動していない（受け箱を開いている人もいない）
    mode = serve.ask_effective_mode(conf)  # auto は、受け箱を開いたことがあれば always、無ければ open
    log = logger(home)

    def answered(view, url):
        # 答えは質問の文で引く。配信サーバーで切り詰めた文ではなく、元の質問の文に付け直す
        stored = [q.get("question") for q in view.get("questions") or []]
        if agent == "codex":
            return answered_codex(view, stored, questions, url)
        answers, notes = {}, {}
        for orig, key in zip(inp.get("questions") or [], stored):
            if key in (view.get("answers") or {}):
                answers[orig["question"]] = view["answers"][key]
            if key in (view.get("annotations") or {}):
                notes[orig["question"]] = view["annotations"][key]
        updated = dict(inp, answers=answers)
        if notes:
            updated["annotations"] = notes
        if dialog:
            spec = {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow", "updatedInput": updated}}
        else:
            spec = {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                    "permissionDecisionReason": "資料のページで答えた", "updatedInput": updated}
        # 後から資料を見返せるよう、ターミナルに資料の URL を出す（開発者にだけ見え、会話の文脈には入らない）
        print(json.dumps({"hookSpecificOutput": spec, "systemMessage": "visual-explain: 資料のページで答えました: %s" % url}))
        return 0

    page_ask(home, conf, mode, questions,
             {"session_id": data.get("session_id"), "cwd": data.get("cwd"), "agent": agent,
              "transcript_path": data.get("transcript_path"), "config_dir": os.environ.get(ACCOUNT_ENV[agent]),
              "terminal_dialog": dialog},
             answered, log)
    return 0


def opencode_main():
    """OpenCode の plugin から呼ばれる入り口。質問とセッションを標準入力の JSON で受け取り、ページで選ばれた
    答えを {"answers": [[...], ...]} で返す（plugin が question ツールの結果にする）。ページに出せないときは
    {"fallback": true} を返し、plugin にいつもどおりターミナルの質問画面を出させる。"""

    def fallback():
        print(json.dumps({"fallback": True}), flush=True)
        return 0

    if configured_mode() == "off" or os.environ.get("VISUAL_EXPLAIN_ASK_CHILD"):
        return fallback()
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    questions = opencode_questions(data)
    cwd = data.get("cwd")
    if not questions or not isinstance(cwd, str) or not os.path.isdir(cwd):
        return fallback()
    sys.path.insert(0, HERE)
    import serve

    home = serve.ask_home()
    conf = serve.load_ask_config(home)
    if not conf.get("token"):
        return fallback()  # まだ一度も配信サーバーを起動していない（受け箱を開いている人もいない）
    mode = serve.ask_effective_mode(conf)  # auto は、受け箱を開いたことがあれば always、無ければ open
    log = logger(home)

    def answered(view, url):
        # OpenCode の question ツールは、質問ごとの配列（選んだ選択肢と、書き足された文）で答える
        print(json.dumps({"answers": opencode_answers(view, questions)}, ensure_ascii=False), flush=True)
        return 0

    # ページで答えが返れば、answered が {"answers": …} を出力済み。出せなかったときだけ fallback を出す
    return 0 if page_ask(home, conf, mode, questions,
                         {"session_id": data.get("session_id"), "cwd": cwd, "agent": "opencode",
                          "config_dir": os.environ.get("OPENCODE_CONFIG_DIR")}, answered, log) else fallback()


if __name__ == "__main__":
    try:
        sys.exit(opencode_main() if hook_agent(sys.argv[1:]) == "opencode" else main())
    except Exception as e:  # どの質問・セッションの前にも動くので、思わぬ失敗でもエージェントを止めない
        try:
            with open(os.path.join(state_home(), "ask-hook.log"), "a", encoding="utf-8") as f:
                f.write("[%s] フックが失敗した: %r\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), e))
        except OSError:
            pass
        sys.exit(0)
