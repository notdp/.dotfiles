#!/usr/bin/env python3
"""传侧栏分区（自建 section / group）：把 SRC 账号的分区和会话归属传给 DST。

分区不在会话索引里，也不在 IndexedDB 里，在 claude_desktop_config.json 的
preferences.epitaxyPrefs 下，按 <accountUuid>/<orgUuid> 分开存（2026-11-30 实测：建一个
分区、把一条会话挪进去，全盘只有这个文件出现了分区 id 和名字）：

  dframe-group-scopes[scope]  = {groups: [{id, name, mode}], assignments: {"code:local_<id>": 分区 id},
                                 order: {分区 id: [会话 key, ...]}}
  dframe-code-sections[scope] = {sections: [内置的 pinned / routines / sessions + 每个分区一项
                                 （kind=manual，id 就是分区 id），带排序、折叠等显示设置], ...}

切号后新账号的 scope 是空的，所以会话传过去了，分区没跟过去；旧账号那份不会被清，
传火时照抄即可，不用像环境 star 那样在切号前快照。

规则跟 pass_fire 一致，传完 DST 跟 SRC 看到的一样：
  SRC 见过的会话（有 local 或墓碑）   归属以 SRC 为准，SRC 没分区的在 DST 也不留
  DST 独有的会话（切号后新建的）     归属原样留着；它所在的分区 SRC 有同名的就并进去，
                                     没有就把这个分区一起留下
  其余 DST 分区                       不留（不然在别的账号删掉的分区，切回来又冒出来）

CCD 把这份配置放在内存里，退出时写回盘，所以只能在 CCD 退出后写：passfire 只打印数字，
真正写入由 merge_presets 的守护进程在 CCD 退出后、重开前调 apply()。写之前整份备份到
~/.claude/ccd-config-backup-<时间>.json。

用法: sections.py <SRC> <DST>            只看数字，不写
      sections.py <SRC> <DST> --apply    CCD 已退出时手动写
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import time

E = os.environ.get          # 下面几个可用环境变量覆盖，只为测试
CONF = os.path.expanduser(E('CCD_DESKTOP_CONFIG', '~/Library/Application Support/Claude/claude_desktop_config.json'))
ROOT = os.path.expanduser(E('CCD_SESSIONS_ROOT', '~/Library/Application Support/Claude/claude-code-sessions'))
BACKUP_ROOT = os.path.expanduser(E('CCD_CONFIG_BACKUP_ROOT', '~/.claude'))
CCD_BIN = E('CCD_BIN', '/Applications/Claude.app/Contents/MacOS/Claude')
GROUPS, SECTIONS = 'dframe-group-scopes', 'dframe-code-sections'
PREFIX = 'code:local_'


def ccd_running():
    out = subprocess.run(['ps', '-axo', 'comm='], capture_output=True, text=True).stdout
    return any(line.strip() == CCD_BIN for line in out.splitlines())


def src_seen(src):
    """SRC 目录见过的会话 id（local 或墓碑）。"""
    d = os.path.join(ROOT, src)
    names = os.listdir(d) if os.path.isdir(d) else []
    return {n.split('_', 1)[1].replace('.json', '') for n in names if n.startswith(('local_', 'deleted_'))}


def merged(src, dst, prefs, seen):
    """返回 ({GROUPS: DST 新 scope, SECTIONS: DST 新 scope 或 None}, 说明)；没东西可传返回 (None, 原因)。"""
    s = (prefs.get(GROUPS) or {}).get(src)
    if not s or not s.get('groups'):
        return None, '分区: SRC 没有自建分区，跳过'
    d = (prefs.get(GROUPS) or {}).get(dst) or {}
    src_ids = {g['id'] for g in s['groups']}
    by_name = {(g['name'], g.get('mode')): g['id'] for g in s['groups']}

    # DST 独有会话的归属：留下，分区按 id、再按名字对到 SRC 的分区上
    d_groups = {g['id']: g for g in d.get('groups', [])}
    mine, same = {}, {}
    for key, gid in (d.get('assignments') or {}).items():
        if key.startswith(PREFIX) and key[len(PREFIX):] in seen:
            continue
        g = d_groups.get(gid)
        if g and gid not in src_ids:
            same[gid] = by_name.get((g['name'], g.get('mode')), gid)
        mine[key] = same.get(gid, gid)
    keep = [g for gid, g in d_groups.items() if same.get(gid) == gid]      # 跟着独有会话留下的 DST 分区

    out = copy.deepcopy(s)
    out['groups'] = out['groups'] + copy.deepcopy(keep)
    out['assignments'] = {**mine, **(s.get('assignments') or {})}
    order = dict(s.get('order') or {})
    for g in keep:
        if g['id'] in (d.get('order') or {}):
            order[g['id']] = d['order'][g['id']]
    out['order'] = order

    sec = None
    s_sec = (prefs.get(SECTIONS) or {}).get(src)
    if s_sec and s_sec.get('sections'):
        sec = copy.deepcopy(s_sec)
        d_sec = {x['id']: x for x in ((prefs.get(SECTIONS) or {}).get(dst) or {}).get('sections', [])}
        nxt = max((x.get('order', 0) for x in sec['sections']), default=-1) + 1
        for g in keep:
            if g['id'] in d_sec:
                sec['sections'].append({**copy.deepcopy(d_sec[g['id']]), 'order': nxt})
                nxt += 1

    note = (f"分区: SRC {len(s['groups'])} 个 / {len(s.get('assignments') or {})} 条归属 -> DST "
            f"（原有 {len(d_groups)} 个 / {len(d.get('assignments') or {})} 条，以 SRC 为准；"
            f"DST 独有会话的归属保留 {len(mine)} 条，跟着留下分区 {len(keep)} 个）")
    return {GROUPS: out, SECTIONS: sec}, note


def plan(src, dst):
    if not os.path.exists(CONF):
        return None, None, f'分区: 没有 {CONF}，跳过'
    conf = json.load(open(CONF))
    prefs = (conf.get('preferences') or {}).get('epitaxyPrefs') or {}
    new, note = merged(src, dst, prefs, src_seen(src))
    return conf, new, note


def apply(src, dst):
    """CCD 退出后把 SRC 的分区写进 DST。返回一行结果说明。"""
    if ccd_running():
        return '分区没写：CCD 还在运行'
    conf, new, note = plan(src, dst)
    if new is None:
        return note
    backup = os.path.join(BACKUP_ROOT, time.strftime('ccd-config-backup-%m%d-%H%M%S.json'))
    shutil.copy2(CONF, backup)
    prefs = conf['preferences']['epitaxyPrefs']
    for key in (GROUPS, SECTIONS):
        if new[key] is not None:
            prefs.setdefault(key, {})[dst] = new[key]
    tmp = CONF + '.ccd-tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as fh:
        json.dump(conf, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, CONF)
    return f'{note}；已写，备份 {backup}'


def main(src, dst, go):
    _, new, note = plan(src, dst)
    print(f"{'' if go else '[dry] '}{note}")
    if go and new is not None:
        print('分区要等 CCD 退出后才能写（退出时 CCD 会把内存里的配置写回盘），由守护进程写，结果看日志里「分区」那行。')
    return new is not None


if __name__ == '__main__':
    a = [x for x in sys.argv[1:] if x != '--apply']
    if len(a) != 2:
        sys.exit(__doc__)
    if '--apply' in sys.argv:
        print(apply(a[0].strip('/'), a[1].strip('/')))
    else:
        main(a[0].strip('/'), a[1].strip('/'), False)
