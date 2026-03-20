# 把zotero某个顶层分类（及其子分类）下的文献导出到指定目录，文件名格式为 "作者 - 年份 - 标题.pdf"。搞这个的目的是偶尔导师让我提交最近整理的论文时, 方便打包直接发出去。
# 需要 Python 3.8+，并安装 sqlite3（通常 Python 自带）和 pandas（可选，用于更复杂的数据处理）。
# 使用前按需修改配置部分。
# 如果zotero未抓取pdf到本地,无法复制。重新去网页面用插件抓取pdf后,再运行脚本即可。

import os
import re
import sqlite3
import shutil
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# 需要修改的配置

# 你的 Zotero 数据目录
ZOTERO_DATA_DIR = r"C:\Users\Y\Zotero"

# 导出到哪里
EXPORT_BASE_DIR = r"E:\TEMP\新建文件夹 (2)\papers"

# 只导出这个顶层分类；如果设为 None，则导出所有顶层分类
TARGET_TOP_COLLECTION = "21-25 编译相关论文"

# 文件名最大长度，避免 Windows 路径过长
MAX_FILENAME_LEN = 160

# 是否覆盖已存在文件
OVERWRITE = False

# 是否打印跳过信息
VERBOSE = True


# 工具

def log(msg: str):
    print(msg)

def sanitize_filename(name: str) -> str:
    """清理 Windows 不允许的文件名字符"""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1F]', '_', name)
    name = re.sub(r'\s+', ' ', name).strip()
    name = name.rstrip('. ')
    return name

def truncate_filename(name: str, max_len: int) -> str:
    if len(name) <= max_len:
        return name
    return name[:max_len].rstrip()

def ensure_dir(path: Path):
    path.mkdir(parents=True, exist_ok=True)

def parse_year(date_str: Optional[str]) -> str:
    if not date_str:
        return "n.d."
    m = re.search(r'(\d{4})', date_str)
    return m.group(1) if m else "n.d."

def safe_copy(src: Path, dst: Path, overwrite: bool = False):
    ensure_dir(dst.parent)
    if dst.exists() and not overwrite:
        return
    shutil.copy2(src, dst)

def uniquify_path(path: Path) -> Path:
    """如果文件重名，自动加 (1), (2)"""
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    i = 1
    while True:
        candidate = parent / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
        i += 1


def hash_file(path: Path) -> str:
    """返回文件内容的 SHA-256 散列（用于去重）。"""
    import hashlib
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(8192), b''):
            h.update(chunk)
    return h.hexdigest()


def remove_duplicate_pdfs(root_dir: Path):
    """在导出目录中删除内容重复的 PDF，只保留一个。"""
    seen = {}
    removed = 0
    for pdf_path in root_dir.rglob('*.pdf'):
        if not pdf_path.is_file():
            continue
        try:
            pdf_hash = hash_file(pdf_path)
        except Exception as e:
            log(f"[去重] 读取失败: {pdf_path}，跳过，错误: {e}")
            continue

        if pdf_hash in seen:
            try:
                pdf_path.unlink()
                removed += 1
                log(f"[去重] 删除重复文件: {pdf_path} (与 {seen[pdf_hash]} 相同)")
            except Exception as e:
                log(f"[去重] 删除失败: {pdf_path}，错误: {e}")
        else:
            seen[pdf_hash] = pdf_path

    log(f"[去重] 完成，删除 {removed} 个重复 PDF")


# 数据库读取

def make_temp_db_copy(zotero_db_path: Path) -> Path:
    tmp_dir = Path(tempfile.mkdtemp(prefix="zotero_export_"))
    tmp_db = tmp_dir / "zotero.sqlite"
    shutil.copy2(zotero_db_path, tmp_db)
    return tmp_db

def connect_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn

def load_collections(conn: sqlite3.Connection) -> Dict[int, dict]:
    rows = conn.execute("""
        SELECT collectionID, collectionName, parentCollectionID
        FROM collections
    """).fetchall()

    collections = {}
    for r in rows:
        collections[r["collectionID"]] = {
            "id": r["collectionID"],
            "name": r["collectionName"],
            "parent_id": r["parentCollectionID"],
            "children": []
        }

    for cid, c in collections.items():
        pid = c["parent_id"]
        if pid in collections:
            collections[pid]["children"].append(cid)

    return collections

def get_top_collection_ids(collections: Dict[int, dict], target_name: Optional[str]) -> List[int]:
    top_ids = [cid for cid, c in collections.items() if c["parent_id"] is None]
    if target_name is None:
        return top_ids
    matched = [cid for cid in top_ids if collections[cid]["name"] == target_name]
    return matched

def get_collection_descendants(collections: Dict[int, dict], root_id: int) -> List[int]:
    result = []
    stack = [root_id]
    while stack:
        cid = stack.pop()
        result.append(cid)
        stack.extend(collections[cid]["children"])
    return result

def build_collection_path(collections: Dict[int, dict], cid: int) -> List[str]:
    parts = []
    cur = cid
    while cur is not None and cur in collections:
        parts.append(collections[cur]["name"])
        cur = collections[cur]["parent_id"]
    return list(reversed(parts))

def get_items_in_collection(conn: sqlite3.Connection, collection_id: int) -> List[int]:
    rows = conn.execute("""
        SELECT itemID
        FROM collectionItems
        WHERE collectionID = ?
    """, (collection_id,)).fetchall()
    return [r["itemID"] for r in rows]

def get_item_type_map(conn: sqlite3.Connection) -> Dict[int, str]:
    rows = conn.execute("""
        SELECT itemTypeID, typeName
        FROM itemTypes
    """).fetchall()
    return {r["itemTypeID"]: r["typeName"] for r in rows}

def get_regular_items(conn: sqlite3.Connection, item_ids: List[int]) -> List[int]:
    if not item_ids:
        return []

    placeholders = ",".join("?" for _ in item_ids)
    rows = conn.execute(f"""
        SELECT i.itemID, it.typeName
        FROM items i
        JOIN itemTypes it ON i.itemTypeID = it.itemTypeID
        WHERE i.itemID IN ({placeholders})
    """, item_ids).fetchall()

    # 排除附件、笔记、注释等
    excluded = {
        "attachment", "note", "annotation"
    }
    return [r["itemID"] for r in rows if r["typeName"] not in excluded]

def get_field_values(conn: sqlite3.Connection, item_id: int) -> Dict[str, str]:
    rows = conn.execute("""
        SELECT f.fieldName, v.value
        FROM itemData d
        JOIN fields f ON d.fieldID = f.fieldID
        JOIN itemDataValues v ON d.valueID = v.valueID
        WHERE d.itemID = ?
    """, (item_id,)).fetchall()
    return {r["fieldName"]: r["value"] for r in rows}

def get_creators(conn: sqlite3.Connection, item_id: int) -> List[Tuple[str, str]]:
    """
    返回 [(firstName, lastName), ...]，按 creator order 排序
    """
    try:
        # 优先使用 creatorData（部分 Zotero 旧版/特定 schema）
        rows = conn.execute("""
            SELECT cd.firstName, cd.lastName, ic.orderIndex
            FROM itemCreators ic
            JOIN creators c ON ic.creatorID = c.creatorID
            JOIN creatorData cd ON c.creatorDataID = cd.creatorDataID
            WHERE ic.itemID = ?
            ORDER BY ic.orderIndex ASC
        """, (item_id,)).fetchall()
    except sqlite3.OperationalError:
        # creatorData 表不存在，退回直接 creators 表
        rows = conn.execute("""
            SELECT c.firstName, c.lastName, ic.orderIndex
            FROM itemCreators ic
            JOIN creators c ON ic.creatorID = c.creatorID
            WHERE ic.itemID = ?
            ORDER BY ic.orderIndex ASC
        """, (item_id,)).fetchall()

    return [(r.get("firstName", "") if isinstance(r, dict) else r[0] or "", 
             r.get("lastName", "") if isinstance(r, dict) else r[1] or "")
            for r in rows]

def build_author_part(creators: List[Tuple[str, str]]) -> str:
    if not creators:
        return "UnknownAuthor"

    first = creators[0]
    first_name, last_name = first
    base = last_name.strip() if last_name.strip() else (first_name.strip() or "UnknownAuthor")

    if len(creators) == 1:
        return base
    return f"{base} et al"

def get_child_attachments(conn: sqlite3.Connection, parent_item_id: int) -> List[sqlite3.Row]:
    rows = conn.execute("""
        SELECT
            ia.itemID AS attachmentItemID,
            ia.parentItemID,
            ia.linkMode,
            ia.path,
            ia.contentType,
            i.key AS attachmentKey
        FROM itemAttachments ia
        JOIN items i ON ia.itemID = i.itemID
        WHERE ia.parentItemID = ?
    """, (parent_item_id,)).fetchall()
    return rows

def resolve_attachment_path(storage_dir: Path, attachment_row: sqlite3.Row) -> Optional[Path]:
    """
    处理 Zotero 附件路径：
    - imported file: path 类似 storage:paper.pdf
    - linked file: 绝对路径或其它形式
    """
    raw_path = attachment_row["path"]
    attachment_key = attachment_row["attachmentKey"]

    if not raw_path:
        return None

    raw_path = raw_path.strip()

    # Zotero 管理的附件
    if raw_path.startswith("storage:"):
        rel_name = raw_path[len("storage:"):].strip()
        file_path = storage_dir / attachment_key / rel_name
        return file_path if file_path.exists() else None

    # Windows 绝对路径，如 C:\...
    if re.match(r"^[A-Za-z]:\\", raw_path):
        p = Path(raw_path)
        return p if p.exists() else None

    # file:// 形式
    if raw_path.startswith("file://"):
        path_str = raw_path[len("file://"):]
        path_str = path_str.replace("/", "\\")
        p = Path(path_str)
        return p if p.exists() else None

    # 其他情况，尝试直接当成本地路径
    p = Path(raw_path)
    return p if p.exists() else None

def choose_best_pdf_attachment(conn: sqlite3.Connection, storage_dir: Path, parent_item_id: int) -> Optional[Path]:
    attachments = get_child_attachments(conn, parent_item_id)

    # 优先 PDF
    pdfs = [a for a in attachments if (a["contentType"] or "").lower() == "application/pdf"]
    candidates = pdfs if pdfs else attachments

    for a in candidates:
        p = resolve_attachment_path(storage_dir, a)
        if p and p.exists():
            return p
    return None

def build_export_filename(conn: sqlite3.Connection, item_id: int, src_suffix: str) -> str:
    fields = get_field_values(conn, item_id)
    creators = get_creators(conn, item_id)

    title = fields.get("title", "").strip() or "Untitled"
    year = parse_year(fields.get("date"))
    author_part = build_author_part(creators)

    title = sanitize_filename(title)
    author_part = sanitize_filename(author_part)
    year = sanitize_filename(year)

    base = f"{author_part} - {year} - {title}"
    base = truncate_filename(base, MAX_FILENAME_LEN)
    return f"{base}{src_suffix}"


# 导出逻辑

def export_collection(
    conn: sqlite3.Connection,
    collections: Dict[int, dict],
    collection_id: int,
    storage_dir: Path,
    export_base_dir: Path
):
    col_path_parts = build_collection_path(collections, collection_id)
    target_dir = export_base_dir.joinpath(*[sanitize_filename(p) for p in col_path_parts])
    ensure_dir(target_dir)

    item_ids = get_items_in_collection(conn, collection_id)
    regular_item_ids = get_regular_items(conn, item_ids)

    exported = 0
    skipped_no_pdf = 0

    for item_id in regular_item_ids:
        pdf_path = choose_best_pdf_attachment(conn, storage_dir, item_id)
        if not pdf_path:
            skipped_no_pdf += 1
            if VERBOSE:
                log(f"[跳过] itemID={item_id} 没有可用 PDF")
            continue

        filename = build_export_filename(conn, item_id, pdf_path.suffix)
        dst = target_dir / filename

        if dst.exists() and not OVERWRITE:
            dst = uniquify_path(dst)

        try:
            safe_copy(pdf_path, dst, overwrite=OVERWRITE)
            exported += 1
            log(f"[导出] {dst}")
        except Exception as e:
            log(f"[失败] itemID={item_id}, 错误: {e}")

    log(f"[完成] 分类: {' / '.join(col_path_parts)} | 导出 {exported} 篇 | 无PDF跳过 {skipped_no_pdf} 篇")


def main():
    zotero_dir = Path(ZOTERO_DATA_DIR)
    export_dir = Path(EXPORT_BASE_DIR)

    zotero_db = zotero_dir / "zotero.sqlite"
    storage_dir = zotero_dir / "storage"

    if not zotero_db.exists():
        raise FileNotFoundError(f"找不到 zotero.sqlite: {zotero_db}")
    if not storage_dir.exists():
        raise FileNotFoundError(f"找不到 storage 目录: {storage_dir}")

    ensure_dir(export_dir)

    log("正在复制 Zotero 数据库到临时目录...")
    temp_db = make_temp_db_copy(zotero_db)

    conn = connect_db(temp_db)
    try:
        collections = load_collections(conn)

        top_ids = get_top_collection_ids(collections, TARGET_TOP_COLLECTION)
        if not top_ids:
            raise ValueError(f"找不到顶层分类: {TARGET_TOP_COLLECTION}")

        for top_id in top_ids:
            all_desc = get_collection_descendants(collections, top_id)
            for cid in all_desc:
                export_collection(conn, collections, cid, storage_dir, export_dir)

        log("\n全部导出完成。")

        # 完成后执行去重，保留唯一的 PDF
        remove_duplicate_pdfs(export_dir)

        log(f"导出目录: {export_dir}")

    finally:
        conn.close()


if __name__ == "__main__":
    main()