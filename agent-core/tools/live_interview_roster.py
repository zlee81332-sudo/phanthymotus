"""Issue a one-time code, redeem it from a Feishu private message, keep the examiner.

Run on the local operator machine. The App Secret is read hidden from the
terminal, passed once to the SDK child on stdin, kept only in memory for the
confirmation reply, and cleared on exit. Does not start Core or the robot.
"""
import argparse
import asyncio
import getpass
import hashlib
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from interview_examiner_roster import ExaminerRoster, RosterError
from interview_self_notice import LiveCredentialAdapter
from interview_feishu import NoticeRejected, NoticeUnavailable, send_private_notice


def stamp():
    return time.strftime('%H:%M:%S')


def open_roster(path, *, code_ttl_s=900):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    if path.stat().st_mode & 0o077:
        raise SystemExit('roster database must not be readable by others (chmod 600)')
    return ExaminerRoster(path, code_ttl_s=code_ttl_s)


def show_roster(roster, app_id):
    rows = roster.list_examiners(app_id)
    if not rows:
        print('No active examiners.', flush=True)
        return
    for row in rows:
        kind = 'external' if row['external'] else 'internal'
        bound = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(row['bound_at']))
        print(f"...{row['open_id'][-6:]}  {kind}  bound {bound}", flush=True)


async def run(app_id, secret, roster, code_ttl_s):
    code = roster.issue_code(app_id)
    print(f'Binding code: {code}', flush=True)
    print(f'Valid for {code_ttl_s}s. Have the examiner send: 绑定 {code}', flush=True)
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / 'tools/interview_feishu_sdk_child.py'),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=8192)
    process.stdin.write((json.dumps({'app_id': app_id, 'secret': secret,
                                     'allow_external': True}) + '\n').encode())
    await process.stdin.drain()
    process.stdin.close()
    client = LiveCredentialAdapter(app_id, secret)

    async def reply(open_id, used_code):
        text = '面试助理：考官绑定成功。后续面试的求助通知将发送到这个私聊。'
        notification_id = hashlib.sha256(
            f'{app_id}:{open_id}:{used_code}'.encode()).hexdigest()[:32]
        try:
            message_id = await send_private_notice(
                client, open_id, text, notification_id, expected_app_id=app_id)
            print(f'[{stamp()}] Confirmation sent: {message_id}', flush=True)
        except (NoticeUnavailable, NoticeRejected):
            print(f'[{stamp()}] Confirmation not sent; binding is kept.', flush=True)
        except Exception:
            print(f'[{stamp()}] Confirmation unconfirmed; binding is kept.', flush=True)

    try:
        while line := await process.stdout.readline():
            try:
                value = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            kind = value.get('type')
            if kind == 'connected':
                print(f'[{stamp()}] SDK connected', flush=True)
            elif kind == 'reconnecting':
                print(f'[{stamp()}] SDK reconnecting', flush=True)
            elif kind == 'error':
                print(f'[{stamp()}] SDK error', flush=True)
            elif kind == 'identity':
                item = value.get('value') or {}
                open_id = item.get('open_id', '')
                try:
                    entry = roster.redeem(item.get('challenge', ''), app_id, open_id,
                                          item.get('sender_tenant', ''), item.get('external') is True)
                except RosterError as error:
                    print(f'[{stamp()}] Binding rejected: {error} '
                          f'(sender ...{open_id[-6:]})', flush=True)
                else:
                    print(f'[{stamp()}] Examiner bound: ...{entry["open_id"][-6:]} '
                          f'external={entry["external"]}', flush=True)
                    await reply(entry['open_id'], item['challenge'])
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app-id', required=True)
    parser.add_argument('--roster-db', required=True, type=Path)
    parser.add_argument('--code-ttl', type=int, default=900)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--list', action='store_true')
    action.add_argument('--revoke-suffix')
    action.add_argument('--issue-only', action='store_true',
                        help='Issue a code for the running production Channel without another SDK connection')
    args = parser.parse_args()
    roster = open_roster(args.roster_db, code_ttl_s=args.code_ttl)
    if args.issue_only:
        code = roster.issue_code(args.app_id)
        print(f"面试 绑定 {code}", flush=True)
        print(f"Valid for {args.code_ttl}s; redeem in the configured Feishu private chat.", flush=True)
        return
    if args.list:
        show_roster(roster, args.app_id)
        return
    if args.revoke_suffix:
        matches = [row for row in roster.list_examiners(args.app_id)
                   if row['open_id'].endswith(args.revoke_suffix)]
        if len(matches) != 1:
            raise SystemExit(f'expected exactly one active examiner for suffix, found {len(matches)}')
        roster.revoke(args.app_id, matches[0]['open_id'])
        print(f'Revoked ...{matches[0]["open_id"][-6:]}', flush=True)
        return
    secret = getpass.getpass('App Secret: ')
    if not 16 <= len(secret) <= 256:
        raise SystemExit('invalid App Secret length')
    try:
        asyncio.run(run(args.app_id, secret, roster, args.code_ttl))
    except KeyboardInterrupt:
        pass
    finally:
        secret = ''


if __name__ == '__main__':
    main()
