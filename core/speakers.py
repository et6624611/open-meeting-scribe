"""
core/speakers.py — 说话人档案管理 / Speaker profile management

作者 / Author: Yongliang Wang
创建 / Created: 2026-09-03
版本 / Version: 1.0.0

职责 / Responsibilities:
  1. 管理全局说话人列表（姓名、角色、备注） / Manage global speaker list (name, role, notes)
  2. 管理会议级 speaker_id → 说话人 映射 / Manage per-meeting speaker_id → speaker mapping
  3. 提供历史复用机制（同一批人开会时快速复用） / Provide history reuse mechanism (quick reuse for same group)

数据文件 / Data files:
  - data/speakers.json：全局说话人档案 / Global speaker profiles
  - data/meeting_mappings.json：会议映射历史（用于复用建议） / Meeting mapping history (for reuse suggestions)
"""

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# 数据目录 / Data directory
DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)

# 数据文件路径 / Data file paths
SPEAKERS_FILE = DATA_DIR / "speakers.json"
MAPPINGS_FILE = DATA_DIR / "meeting_mappings.json"


# ============================================================
# 未命名说话人归一化公共入口（REQ-SPK-RN-BE BE-R3）
# ============================================================
#
# 约定：「空字符串 = 未命名」为数据层形态；历史存量占位名（Speaker N /
# Speaker One…Ten / 说话人N / 发言人N）在**读取侧**一律收敛为空串参与
# D5「未识别 N 人」聚合，存量 task JSON 不改写（H4/BE-R4）。
# 正则为需求口径超集（初审意见书 D6 裁决，与前端 T2 判定器同源）；
# 锚定整串避免误伤「Speaker 3 张工」这类含编号的真实名。

_PLACEHOLDER_WORDS = "One|Two|Three|Four|Five|Six|Seven|Eight|Nine|Ten"
PLACEHOLDER_NAME_RE = re.compile(
    rf"^\s*(?:Speaker\s+\d+|Speaker\s+(?:{_PLACEHOLDER_WORDS})|说话人\s*\d+|发言人\s*\d+)\s*$",
    re.IGNORECASE,
)


def is_unnamed_speaker(name: object) -> bool:
    """姓名无效=未命名：空/空白/非字符串，或整串命中编号占位模式（含历史存量变体）。"""
    if not isinstance(name, str):
        return True
    stripped = name.strip()
    return not stripped or bool(PLACEHOLDER_NAME_RE.match(stripped))


def normalize_speaker_name(name: object) -> str:
    """单值归一：占位/空白收敛为 ""，真实姓名去首尾空白后原样返回。"""
    if is_unnamed_speaker(name):
        return ""
    return name.strip()


def normalize_speaker_mapping(mapping: dict | None) -> dict:
    """读取侧归一化：供 summarize / chapters / projects / chat / text_bridge 等
    全部下游唯一复用。键结构不变（可枚举、可计数），占位/空白值收敛为 ""。"""
    if not mapping:
        return {}
    return {k: normalize_speaker_name(v) for k, v in mapping.items()}


# ============================================================
# 参会人名单（roster）——档案 UUID 引用 / Meeting roster with speaker refs
# ============================================================
#
# 条目契约：{"id": <说话人档案 UUID 或 "">, "name": <存取姓名>}。
# 从档案选择加入的参会人带 id，改名后读取侧按档案当前姓名实时解析（改名即同步）；
# 纯手打/历史字符串条目 id 为空，按存取名展示。旧格式（纯字符串数组）读取时归一为
# id="" 的条目，存量数据零迁移。


def normalize_roster_entry(entry: object) -> dict | None:
    """单条归一：str（旧格式/手打名）→ {id:"", name}；dict → {id, name}；空条目返回 None。"""
    if isinstance(entry, dict):
        rid = str(entry.get("id") or "").strip()
        name = normalize_speaker_name(entry.get("name"))
        if not rid and not name:
            return None
        return {"id": rid, "name": name}
    name = normalize_speaker_name(entry)
    return {"id": "", "name": name} if name else None


def normalize_roster(roster: object) -> list[dict]:
    """roster 归一 + 去重（按姓名去重，再按 id 去重），兼容旧字符串数组。"""
    if not roster:
        return []
    out: list[dict] = []
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    for entry in roster:
        item = normalize_roster_entry(entry)
        if not item:
            continue
        rid = item["id"]
        name = item["name"]
        if name and name in seen_names:
            continue
        if rid and rid in seen_ids:
            continue
        if rid:
            seen_ids.add(rid)
        if name:
            seen_names.add(name)
        out.append(item)
    return out


def resolve_roster(
    roster: object,
    name_by_id: dict[str, str] | None = None,
) -> list[dict]:
    """读取侧解析：带 id 且档案存在的条目取档案当前姓名（改名实时生效），否则用存取名。

    name_by_id：可选 {uuid: name} 快照，批量列表场景由调用方读一次档案后传入，避免逐条读盘。
    旧格式（无 id）条目若姓名在档案中唯一命中，则补挂该档案 id（不落盘），
    使后续改名也能实时跟随。
    """
    items = normalize_roster(roster)
    if not items:
        return []
    if name_by_id is None:
        name_by_id = get_speaker_name_map()
    # 姓名 → 档案 id（仅唯一命中可回填，重名不猜） / Unique-name → uuid for legacy backfill
    ids_by_name: dict[str, list[str]] = {}
    for uid, name in name_by_id.items():
        normalized = normalize_speaker_name(name)
        if normalized:
            ids_by_name.setdefault(normalized, []).append(uid)
    out: list[dict] = []
    for item in items:
        rid = item["id"]
        name = item["name"]
        if not rid:
            matched = ids_by_name.get(name) or []
            if len(matched) == 1:
                rid = matched[0]
        live = name_by_id.get(rid) if rid else None
        out.append({"id": rid, "name": live or name})
    return out


def roster_names(
    roster: object,
    name_by_id: dict[str, str] | None = None,
) -> list[str]:
    """展平为姓名列表（去重、去空），供检索 / AI 上下文等按名消费方复用。"""
    out: list[str] = []
    seen: set[str] = set()
    for item in resolve_roster(roster, name_by_id):
        name = item["name"]
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


# ============================================================
# 数据模型 / Data models
# ============================================================

class Speaker:
    """说话人档案 / Speaker profile"""
    def __init__(
        self,
        speaker_id: str,
        name: str,
        role: str = "",
        note: str = "",
        created_at: str = "",
        linked_user_id: str | None = None,
    ):
        self.speaker_id = speaker_id  # 唯一标识（UUID 或自定义） / Unique ID (UUID or custom)
        self.name = name              # 姓名 / Name
        self.role = role              # 角色/职位（可选） / Role/title (optional)
        self.note = note              # 备注（可选） / Notes (optional)
        self.created_at = created_at or datetime.now().isoformat()
        self.linked_user_id = linked_user_id  # 关联的系统用户 ID（可选） / Linked system user ID (optional)

    def to_dict(self) -> dict:
        return {
            "speaker_id": self.speaker_id,
            "name": self.name,
            "role": self.role,
            "note": self.note,
            "created_at": self.created_at,
            "linked_user_id": self.linked_user_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Speaker":
        return cls(
            speaker_id=data["speaker_id"],
            name=data["name"],
            role=data.get("role", ""),
            note=data.get("note", ""),
            created_at=data.get("created_at", ""),
            linked_user_id=data.get("linked_user_id"),
        )


class MeetingMapping:
    """会议映射记录（用于历史复用） / Meeting mapping record (for history reuse)"""
    def __init__(
        self,
        meeting_id: str,
        meeting_name: str,
        mapping: dict[int, str],  # speaker_id → speaker.speaker_id
        created_at: str = "",
    ):
        self.meeting_id = meeting_id
        self.meeting_name = meeting_name
        self.mapping = mapping  # {0: "uuid1", 1: "uuid2"}
        self.created_at = created_at or datetime.now().isoformat()

    def to_dict(self) -> dict:
        return {
            "meeting_id": self.meeting_id,
            "meeting_name": self.meeting_name,
            "mapping": self.mapping,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "MeetingMapping":
        # mapping 的 key 需要转回 int / Mapping keys need to be converted back to int
        mapping = {int(k): v for k, v in data.get("mapping", {}).items()}
        return cls(
            meeting_id=data["meeting_id"],
            meeting_name=data["meeting_name"],
            mapping=mapping,
            created_at=data.get("created_at", ""),
        )


# ============================================================
# 全局说话人档案 / Global speaker profiles
# ============================================================

def load_speakers() -> list[Speaker]:
    """加载全局说话人列表 / Load global speaker list"""
    if not SPEAKERS_FILE.exists():
        return []
    try:
        with open(SPEAKERS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return [Speaker.from_dict(item) for item in data]
    except Exception as e:
        logger.error(f"加载说话人档案失败: {e}")
        return []


def save_speakers(speakers: list[Speaker]) -> None:
    """保存全局说话人列表 / Save global speaker list"""
    try:
        data = [s.to_dict() for s in speakers]
        from core.fs_atomic import atomic_write_json
        atomic_write_json(SPEAKERS_FILE, data)
        logger.info(f"说话人档案已保存: {len(speakers)} 人")
    except Exception as e:
        logger.error(f"保存说话人档案失败: {e}")


def add_speaker(name: str, role: str = "", note: str = "") -> Speaker:
    """添加说话人 / Add speaker"""
    import uuid
    speakers = load_speakers()
    new_speaker = Speaker(
        speaker_id=str(uuid.uuid4()),
        name=name,
        role=role,
        note=note,
    )
    speakers.append(new_speaker)
    save_speakers(speakers)
    logger.info(f"添加说话人: {name}")
    return new_speaker


def update_speaker(speaker_id: str, name: str = None, role: str = None, note: str = None) -> Optional[Speaker]:
    """更新说话人信息 / Update speaker info"""
    speakers = load_speakers()
    for s in speakers:
        if s.speaker_id == speaker_id:
            if name is not None:
                s.name = name
            if role is not None:
                s.role = role
            if note is not None:
                s.note = note
            save_speakers(speakers)
            logger.info(f"更新说话人: {s.name}")
            return s
    return None


def delete_speaker(speaker_id: str) -> bool:
    """删除说话人 / Delete speaker"""
    speakers = load_speakers()
    new_speakers = [s for s in speakers if s.speaker_id != speaker_id]
    if len(new_speakers) < len(speakers):
        save_speakers(new_speakers)
        logger.info(f"删除说话人: {speaker_id}")
        return True
    return False


def get_speaker_by_id(speaker_id: str) -> Optional[Speaker]:
    """根据 speaker_id 获取说话人 / Get speaker by speaker_id"""
    speakers = load_speakers()
    for s in speakers:
        if s.speaker_id == speaker_id:
            return s
    return None


def set_linked_user(speaker_id: str, user_id: str) -> Optional[Speaker]:
    """
    将说话人关联到系统用户 / Link speaker to system user. 同一用户只能关联一个说话人 / One user can only be linked to one speaker.

    如果该 user_id 已关联其他说话人，先解除旧关联 / If user_id is already linked to another speaker, unlink first.
    """
    speakers = load_speakers()
    target = None
    for s in speakers:
        if s.speaker_id == speaker_id:
            target = s
        elif s.linked_user_id == user_id:
            s.linked_user_id = None
    if not target:
        return None
    target.linked_user_id = user_id
    save_speakers(speakers)
    logger.info(f"说话人关联用户: {target.name} → user={user_id}")
    return target


def clear_linked_user(speaker_id: str) -> Optional[Speaker]:
    """解除说话人的用户关联 / Unlink speaker from system user"""
    speakers = load_speakers()
    for s in speakers:
        if s.speaker_id == speaker_id:
            s.linked_user_id = None
            save_speakers(speakers)
            logger.info(f"解除说话人用户关联: {s.name}")
            return s
    return None


def find_speaker_by_name(name: str) -> Optional[Speaker]:
    """根据姓名查找说话人（精确匹配） / Find speaker by name (exact match)

    重名多命中时返回 None 并告警——静默取首个会把身份（声纹/账号挂接）系到错误的人，
    调用方按「未找到」走新建流程，重复可见可修，错绑不可逆。
    """
    matches = [s for s in load_speakers() if s.name == name]
    if len(matches) > 1:
        logger.warning(f"姓名「{name}」命中 {len(matches)} 个说话人档案，放弃按名反查（需人工消歧）")
        return None
    return matches[0] if matches else None


def get_speaker_name_map() -> dict[str, str]:
    """获取 speaker_id → name 的映射表 / Get speaker_id → name mapping"""
    speakers = load_speakers()
    return {s.speaker_id: s.name for s in speakers}


# 消歧后缀最大长度（备注/角色为自由文本，超长截断） / Max disambiguation suffix length
DISPLAY_SUFFIX_MAX = 8


def resolve_display_names(uuids) -> dict[str, str]:
    """同会重名消歧显示名派生（唯一真源） / Per-meeting duplicate-name disambiguation (single source).

    输入本场绑定的 UUID 集合，输出 {uuid: 显示名}：
    - 集合内同名 ≥2 才追加后缀「name · 备注」；备注空退角色，再退序号「name 2」
    - 不同名原样返回底库姓名；查不到档案的 uuid 不出现在结果中
    - 纯派生，不落盘、不改底库 / Pure derivation: no persistence, registry untouched
    """
    by_id = {s.speaker_id: s for s in load_speakers()}
    picked = [by_id[u] for u in uuids if u in by_id]
    counts: dict[str, int] = {}
    for s in picked:
        counts[s.name] = counts.get(s.name, 0) + 1
    result: dict[str, str] = {}
    seq: dict[str, int] = {}
    for s in picked:
        if counts.get(s.name, 0) < 2:
            result[s.speaker_id] = s.name
            continue
        raw = (s.note or "").strip() or (s.role or "").strip()
        if raw:
            suffix = raw[:DISPLAY_SUFFIX_MAX] + "…" if len(raw) > DISPLAY_SUFFIX_MAX else raw
            result[s.speaker_id] = f"{s.name} · {suffix}"
        else:
            seq[s.name] = seq.get(s.name, 0) + 1
            result[s.speaker_id] = f"{s.name} {seq[s.name]}"
    return result


# ============================================================
# 会议映射管理 / Meeting mapping management
# ============================================================

def load_mappings() -> list[MeetingMapping]:
    """加载会议映射历史 / Load meeting mapping history"""
    if not MAPPINGS_FILE.exists():
        return []
    try:
        with open(MAPPINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return [MeetingMapping.from_dict(item) for item in data]
    except Exception as e:
        logger.error(f"加载会议映射失败: {e}")
        return []


def save_mappings(mappings: list[MeetingMapping]) -> None:
    """保存会议映射历史 / Save meeting mapping history"""
    try:
        data = [m.to_dict() for m in mappings]
        from core.fs_atomic import atomic_write_json
        atomic_write_json(MAPPINGS_FILE, data)
        logger.info(f"会议映射已保存: {len(mappings)} 条")
    except Exception as e:
        logger.error(f"保存会议映射失败: {e}")


def save_meeting_mapping(
    meeting_id: str,
    meeting_name: str,
    mapping: dict[int, str],
) -> MeetingMapping:
    """保存一次会议的映射关系 / Save mapping for one meeting"""
    mappings = load_mappings()
    # 如果已存在则更新 / Update if exists
    for m in mappings:
        if m.meeting_id == meeting_id:
            m.mapping = mapping
            m.created_at = datetime.now().isoformat()
            save_mappings(mappings)
            return m
    # 否则新增 / Otherwise create new
    new_mapping = MeetingMapping(
        meeting_id=meeting_id,
        meeting_name=meeting_name,
        mapping=mapping,
    )
    mappings.append(new_mapping)
    save_mappings(mappings)
    logger.info(f"保存会议映射: {meeting_name}, {len(mapping)} 人")
    return new_mapping


def get_latest_mapping() -> Optional[MeetingMapping]:
    """获取最近一次会议映射（用于复用建议） / Get latest meeting mapping (for reuse suggestions)"""
    mappings = load_mappings()
    if not mappings:
        return None
    # 按时间倒序 / Sort by time descending
    mappings.sort(key=lambda x: x.created_at, reverse=True)
    return mappings[0]


def get_mapping_by_meeting_id(meeting_id: str) -> Optional[MeetingMapping]:
    """根据会议 ID 获取映射 / Get mapping by meeting ID"""
    mappings = load_mappings()
    for m in mappings:
        if m.meeting_id == meeting_id:
            return m
    return None


# ============================================================
# 姓名映射应用 / Speaker name application
# ============================================================

def apply_speaker_names(
    dialogue: list[dict],
    mapping: dict[int, str],  # speaker_id → speaker.speaker_id (UUID)
) -> list[dict]:
    """
    将 speaker_id 映射为真实姓名，应用到对话稿 / Map speaker_id to real names, apply to dialogue.

    Args:
        dialogue: 原始对话稿（speaker_id 为数字） / Original dialogue (speaker_id is numeric)
        mapping: 映射关系 / Mapping {0: "uuid1", 1: "uuid2"}

    Returns:
        应用姓名后的对话稿（新增 speaker_name 字段） / Dialogue with names applied (new speaker_name field)
    """
    if not dialogue:
        return dialogue

    # 同会重名消歧：uuid → 显示名（resolve_display_names 唯一真源） / Disambiguated uuid → display name
    display_map = resolve_display_names(mapping.values())

    result = []
    for item in dialogue:
        sid = item.get("speaker_id", 0)
        speaker_uuid = mapping.get(sid)
        # BE-R1：查不到档案→空串（未命名），不再持久化 Speaker 编号默认名；
        # 展示层按 D5「未识别」口径聚合（前端 T2 / 读取侧归一化）。
        speaker_name = normalize_speaker_name(display_map.get(speaker_uuid)) if speaker_uuid else ""

        new_item = dict(item)
        new_item["speaker_name"] = speaker_name
        result.append(new_item)

    logger.info(f"应用姓名映射: {len(mapping)} 人")
    return result


def resolve_speaker_names(mapping: dict[int, str]) -> dict[int, str]:
    """将 {speaker_id: uuid} 解析为 {speaker_id: 显示名}（仅保留能解析到非空姓名的条目）。
    Resolve {speaker_id: uuid} to {speaker_id: display_name}, keeping only entries with a non-empty name.
    同会重名时显示名经 resolve_display_names 消歧（备注/角色/序号后缀）。"""
    display_map = resolve_display_names(mapping.values())
    out: dict[int, str] = {}
    for sid, uuid in mapping.items():
        name = display_map.get(uuid)
        if name:
            out[sid] = name
    return out


def replace_speaker_labels(text: str, name_by_sid: dict[int, str]) -> tuple[str, int]:
    """将文本中的通用说话人标签原地替换为真实姓名（轻量启发式，不调用 LLM）。
    In-place replace generic speaker labels with real names (lightweight heuristic, no LLM).

    标签编号约定与 core/summarize 提示词一致：`Speaker {sid+1}` / `说话人{sid+1}`。
    使用 `(?!\\d)` 负向前瞻避免 `说话人1` 命中 `说话人10/11…` 的前缀。

    Args:
        text: 待处理文本（纪要正文 / 决策描述等）
        name_by_sid: {speaker_id: 真实姓名}

    Returns:
        (替换后的文本, 替换命中次数)
    """
    if not text or not name_by_sid:
        return text, 0
    total = 0
    for sid, name in name_by_sid.items():
        n = sid + 1
        for tpl in ("说话人{n}(?!\\d)", "发言人{n}(?!\\d)", r"Speaker\s*{n}(?!\\d)"):
            pattern = re.compile(tpl.format(n=n))
            text, cnt = pattern.subn(name, text)
            total += cnt
    return text, total


def build_speaker_prompt(dialogue: list[dict]) -> str:
    """Build speaker name description for summary prompt.

    Returns:
        e.g. "Speaker 1 = Alice, Speaker 2 = Bob"
    """
    seen_sids: set[int] = set()
    parts = []
    for item in dialogue:
        sid = item.get("speaker_id", 0)
        if sid in seen_sids:
            continue
        seen_sids.add(sid)
        # Speaker N 仅作 prompt 内结构定位标签；姓名读取侧归一，未命名以中性措辞占位（O3 保守口径）。
        name = normalize_speaker_name(item.get("speaker_name")) or "（未命名）"
        parts.append(f"Speaker {sid + 1} = {name}")
    return ", ".join(parts)
