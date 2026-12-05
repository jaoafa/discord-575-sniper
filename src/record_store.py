import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone

from .senryu.chain import ChainEntry
from .senryu.praise import LastSenryu
from .senryu.tokenizer import Morpheme


@dataclass
class RecordSummary:
    """/senryu delete の一覧・プレビュー表示に必要な records の要約情報。"""

    id: int
    part1: str
    part2: str
    part3: str
    part4: str | None
    part5: str | None
    detected_at: str


_KEYWORD_COLUMNS = ("part1", "part2", "part3", "part4", "part5")


def _escape_like_pattern(keyword: str) -> str:
    """LIKE 検索用に keyword 中のワイルドカード文字(%, _)をエスケープする。

    エスケープしないと keyword に含まれる % や _ がユーザーの意図しない
    ワイルドカードとして働き、部分一致の絞り込み結果が想定と異なってしまう。
    """
    return keyword.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def _build_keyword_clause(keyword: str | None) -> tuple[str, list[object]]:
    """keyword による絞り込み条件(部分一致)の SQL 断片とプレースホルダ用パラメータを組み立てる。

    keyword が None の場合は絞り込みなし(空文字列・空リスト)を返す。
    """
    if keyword is None:
        return "", []
    clause = " AND (" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in _KEYWORD_COLUMNS) + ")"
    pattern = f"%{_escape_like_pattern(keyword)}%"
    return clause, [pattern] * len(_KEYWORD_COLUMNS)


class RecordStore:
    """検出した川柳を SQLite に永続化するクラス。

    件数・期間の制限は設けず、全件を永続的に保存する
    (レコードのローテーションは今回のスコープ外だが、投稿者自身による個別削除は
    `delete_record` でサポートする)。
    """

    def __init__(self, db_path: str):
        """RecordStore を初期化し、SQLite データベースを作成・接続する。

        Args:
            db_path: SQLite データベースファイルのパス。
        """
        # check_same_thread=False: 呼び出し側で asyncio.to_thread を使い、
        # イベントループをブロックしないよう別スレッドから呼び出すため。
        # ただし sqlite3 コネクションは複数スレッドからの同時アクセスに対して
        # 安全ではないため、_lock で書き込みを直列化する。
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                detected_at TEXT NOT NULL,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                part1 TEXT NOT NULL,
                part2 TEXT NOT NULL,
                part3 TEXT NOT NULL,
                part4 TEXT,
                part5 TEXT,
                morphemes_json TEXT NOT NULL,
                app_version TEXT
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chain_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                detected_at TEXT NOT NULL,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                pattern TEXT NOT NULL,
                parts_json TEXT NOT NULL,
                app_version TEXT
            )
            """
        )
        self._migrate_add_tanka_columns()
        self._migrate_add_app_version_column()
        self._migrate_add_evaluation_columns()
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS praises (
                source TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (source, source_id)
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS praise_users (
                source TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (source, source_id, user_id)
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS disapprovals (
                source TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (source, source_id, user_id)
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS approvals (
                source TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (source, source_id, user_id)
            )
            """
        )
        self._conn.commit()

    def _migrate_add_tanka_columns(self) -> None:
        """part1〜part3 の3列時代に作成された既存 DB に part4/part5 列を追加する。

        CREATE TABLE IF NOT EXISTS は既存テーブルに新規列を追加しないため、
        旧スキーマの DB ファイルに対してはこのマイグレーションが必要。
        """
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(records)")}
        if "part4" not in columns:
            self._conn.execute("ALTER TABLE records ADD COLUMN part4 TEXT")
        if "part5" not in columns:
            self._conn.execute("ALTER TABLE records ADD COLUMN part5 TEXT")

    def _migrate_add_app_version_column(self) -> None:
        """app_version 列が無い時代に作成された既存 DB に app_version 列を追加する。

        CREATE TABLE IF NOT EXISTS は既存テーブルに新規列を追加しないため、
        旧スキーマの DB ファイルに対してはこのマイグレーションが必要。
        マイグレーション前に挿入された既存レコードの app_version は
        NULL のままとなる(遡及付与はスコープ外)。
        """
        records_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(records)")}
        if "app_version" not in records_columns:
            self._conn.execute("ALTER TABLE records ADD COLUMN app_version TEXT")
        chain_records_columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(chain_records)")
        }
        if "app_version" not in chain_records_columns:
            self._conn.execute("ALTER TABLE chain_records ADD COLUMN app_version TEXT")

    def _migrate_add_evaluation_columns(self) -> None:
        """検出品質の評価用の列(全体一致度・スコア・Bot の返信メッセージ ID)を既存 DB に追加する。

        CREATE TABLE IF NOT EXISTS は既存テーブルに新規列を追加しないため、
        旧スキーマの DB ファイルに対してはこのマイグレーションが必要。
        マイグレーション前に挿入された既存レコードの新規列は NULL のままとなる
        (原文を保存していないため遡及計算はできない)。
        """
        records_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(records)")}
        for column, column_type in (
            ("overall_match", "REAL"),
            ("score", "REAL"),
            ("reply_message_id", "INTEGER"),
        ):
            if column not in records_columns:
                self._conn.execute(f"ALTER TABLE records ADD COLUMN {column} {column_type}")
        chain_records_columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(chain_records)")
        }
        if "reply_message_id" not in chain_records_columns:
            self._conn.execute("ALTER TABLE chain_records ADD COLUMN reply_message_id INTEGER")

    def add_record(
        self,
        *,
        guild_id: int,
        channel_id: int,
        user_id: int,
        message_id: int,
        parts: tuple[str, ...],
        morphemes: list[Morpheme],
        app_version: str,
        overall_match: float | None = None,
        score: float | None = None,
        reply_message_id: int | None = None,
    ) -> int:
        """検出した川柳・短歌を1件記録する。

        Args:
            guild_id: 検出元メッセージが投稿されたギルドの ID。
            channel_id: 検出元メッセージが投稿されたチャンネルの ID。
            user_id: 検出元メッセージの投稿者 ID。
            message_id: 検出元メッセージの ID。
            parts: 各パートのテキスト。川柳(3要素)または短歌(5要素)。
                mora=0(記号・空白)の形態素は除去済み。
            morphemes: 採用された部分に対応する形態素のリスト(フィルタ前)。
                mora=0 の形態素も含むため、surface を単純結合しても parts とは一致しない。
            app_version: 検出時に稼働していた discord-575-sniper のバージョン。
            overall_match: 候補がメッセージ全体の何割を占めるか(Candidate.coverage)。
            score: 候補の質のスコア(Candidate.score)。抑制レベル別の品質比較に使う。
            reply_message_id: Bot が送った検出返信メッセージの ID(返信失敗時は None)。
                リアクションによる評価の引き当てに使う。PraiseTracker の
                reply_message_id(返信先の元メッセージの ID)とは別物。

        Returns:
            挿入した行の id(records.id)。PraiseTracker が「直前の詠み」を
            識別するための source_id として使う。
        """
        detected_at = datetime.now(timezone.utc).isoformat()
        morphemes_json = json.dumps(
            [
                {
                    "surface": m.surface,
                    "reading": m.reading,
                    "pos": m.pos,
                    "mora": m.mora,
                    "pos_sub": m.pos_sub,
                    "conj_type": m.conj_type,
                    "conj_form": m.conj_form,
                }
                for m in morphemes
            ],
            ensure_ascii=False,
        )
        part4 = parts[3] if len(parts) >= 4 else None
        part5 = parts[4] if len(parts) >= 5 else None
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO records (
                    detected_at, guild_id, channel_id, user_id, message_id,
                    part1, part2, part3, part4, part5, morphemes_json, app_version,
                    overall_match, score, reply_message_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    detected_at,
                    guild_id,
                    channel_id,
                    user_id,
                    message_id,
                    parts[0],
                    parts[1],
                    parts[2],
                    part4,
                    part5,
                    morphemes_json,
                    app_version,
                    overall_match,
                    score,
                    reply_message_id,
                ),
            )
            self._conn.commit()
            return cursor.lastrowid

    def has_recent_record(
        self, *, channel_id: int, parts: tuple[str, ...], since: str
    ) -> bool:
        """同一チャンネルに、同じ連結テキストの詠みが since 以降に記録済みかを返す。

        投稿者は問わない。連結テキストで比較するため、川柳と短歌は区別されるが、
        パートの区切り位置だけが違う詠みは同一とみなす。

        Args:
            channel_id: 対象チャンネルの ID。
            parts: 検出した詠みの各パート。
            since: この時刻以降(境界を含む)の記録を対象にする ISO 8601 UTC 文字列。
                detected_at と同じ形式のため文字列比較で時刻順になる。

        Returns:
            該当する records が1件でもあれば True。
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM records
                WHERE channel_id = ? AND detected_at >= ?
                  AND part1 || part2 || part3 || COALESCE(part4, '') || COALESCE(part5, '') = ?
                LIMIT 1
                """,
                (channel_id, since, "".join(parts)),
            ).fetchone()
        return row is not None

    def add_chain_record(
        self,
        *,
        guild_id: int,
        channel_id: int,
        kind: str,
        pattern: tuple[int, ...],
        parts: list[ChainEntry],
        app_version: str,
        reply_message_id: int | None = None,
    ) -> int:
        """複数メッセージ結合により検出した川柳(独吟・連歌)を1件記録する。

        Args:
            guild_id: 検出元メッセージ群が投稿されたギルドの ID。
            channel_id: 検出元メッセージ群が投稿されたチャンネルの ID。
            kind: "独吟" または "連歌"。
            pattern: 一致したモーラ数パターン(現時点では常に (5, 7, 5)。
                将来の拡張に備え固定値ではなく引数として受け取る)。
            parts: 一致した各パート(ChainEntry のリスト、3件)。
            app_version: 検出時に稼働していた discord-575-sniper のバージョン。
            reply_message_id: Bot が送った検出返信メッセージの ID(返信失敗時は None)。

        Returns:
            挿入した行の id(chain_records.id)。PraiseTracker が「直前の詠み」を
            識別するための source_id として使う。
        """
        detected_at = datetime.now(timezone.utc).isoformat()
        pattern_str = "-".join(str(n) for n in pattern)
        parts_json = json.dumps(
            [
                {
                    "text": p.text,
                    "user_id": p.user_id,
                    "message_id": p.message_id,
                    "mora": p.mora,
                }
                for p in parts
            ],
            ensure_ascii=False,
        )
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO chain_records (
                    detected_at, guild_id, channel_id, kind, pattern, parts_json, app_version,
                    reply_message_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    detected_at, guild_id, channel_id, kind, pattern_str, parts_json,
                    app_version, reply_message_id,
                ),
            )
            self._conn.commit()
            return cursor.lastrowid

    def register_praise(self, *, source: str, source_id: int, user_id: int) -> int | None:
        """指定した詠みへの「あっぱれ」を1件記録する。

        Args:
            source: 詠みの由来。"record"(単一メッセージ検出)または
                "chain_record"(独吟・連歌検出)。
            source_id: source に対応するテーブル(records/chain_records)の id。
            user_id: あっぱれを送ったユーザーの ID。

        Returns:
            加算後のあっぱれカウント数。指定したユーザーがその詠みに対して
            既にあっぱれ済みの場合は、カウントを加算せず None を返す。
        """
        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM praise_users WHERE source = ? AND source_id = ? AND user_id = ?",
                (source, source_id, user_id),
            ).fetchone()
            if existing is not None:
                return None
            self._conn.execute(
                "INSERT INTO praise_users (source, source_id, user_id) VALUES (?, ?, ?)",
                (source, source_id, user_id),
            )
            self._conn.execute(
                """
                INSERT INTO praises (source, source_id, count) VALUES (?, ?, 1)
                ON CONFLICT(source, source_id) DO UPDATE SET count = count + 1
                """,
                (source, source_id),
            )
            row = self._conn.execute(
                "SELECT count FROM praises WHERE source = ? AND source_id = ?",
                (source, source_id),
            ).fetchone()
            self._conn.commit()
            return row[0]

    def find_source_by_reply_message_id(self, message_id: int) -> tuple[str, int] | None:
        """Bot の検出返信メッセージ ID から、対応する詠みの (source, source_id) を引く。

        Args:
            message_id: Bot が送った検出返信メッセージの ID。

        Returns:
            records に一致すれば ("record", id)、chain_records に一致すれば
            ("chain_record", id)。どちらにも無ければ None。
        """
        with self._lock:
            for source, table in (("record", "records"), ("chain_record", "chain_records")):
                row = self._conn.execute(
                    f"SELECT id FROM {table} WHERE reply_message_id = ?", (message_id,)
                ).fetchone()
                if row is not None:
                    return (source, row[0])
        return None

    def find_senryu_by_message_id(self, message_id: int, channel_id: int) -> LastSenryu | None:
        """メッセージ ID から、そのメッセージが指す詠みを引く(返信形式のあっぱれの対象解決用)。

        Bot の検出返信、または詠み元メッセージ(連歌・独吟は各パートの元メッセージ)の
        ID が一致する詠みを、指定チャンネル内から探す。

        Args:
            message_id: 返信先メッセージの ID。
            channel_id: あっぱれが送られたチャンネルの ID。他チャンネルの詠みは対象外。

        Returns:
            一致した詠み。records を chain_records より優先し、同一テーブル内では id が
            最大のものを1件返す。一致しなければ None。detected_at は期限判定に使わない
            経路のため 0.0 固定。
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, user_id, message_id FROM records
                WHERE channel_id = ? AND (message_id = ? OR reply_message_id = ?)
                ORDER BY id DESC LIMIT 1
                """,
                (channel_id, message_id, message_id),
            ).fetchone()
            if row is not None:
                return LastSenryu(
                    source="record",
                    source_id=row[0],
                    channel_id=channel_id,
                    reply_message_id=row[2],
                    author_user_ids=frozenset({row[1]}),
                    detected_at=0.0,
                )
            row = self._conn.execute(
                """
                SELECT id, parts_json FROM chain_records
                WHERE channel_id = ? AND (
                    reply_message_id = ? OR EXISTS (
                        SELECT 1 FROM json_each(chain_records.parts_json)
                        WHERE json_extract(value, '$.message_id') = ?
                    )
                )
                ORDER BY id DESC LIMIT 1
                """,
                (channel_id, message_id, message_id),
            ).fetchone()
        if row is None:
            return None
        parts = json.loads(row[1])
        return LastSenryu(
            source="chain_record",
            source_id=row[0],
            channel_id=channel_id,
            reply_message_id=parts[-1]["message_id"],
            author_user_ids=frozenset(p["user_id"] for p in parts),
            detected_at=0.0,
        )

    def register_disapproval(self, *, source: str, source_id: int, user_id: int) -> bool:
        """指定した詠みへの否定評価(誤検出の指摘)を1件記録する。

        Args:
            source: 詠みの由来。"record" または "chain_record"。
            source_id: source に対応するテーブルの id。
            user_id: 否定評価をしたユーザーの ID。

        Returns:
            新規に記録できた場合 True。同じユーザーが既に評価済みの場合は False。
        """
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO disapprovals (source, source_id, user_id) VALUES (?, ?, ?)",
                (source, source_id, user_id),
            )
            self._conn.commit()
        return cursor.rowcount > 0

    def remove_disapproval(self, *, source: str, source_id: int, user_id: int) -> bool:
        """指定した詠みへの否定評価を取り消す(リアクションの取消に対応する)。

        Returns:
            記録を削除できた場合 True。該当する記録が無かった場合 False。
        """
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM disapprovals WHERE source = ? AND source_id = ? AND user_id = ?",
                (source, source_id, user_id),
            )
            self._conn.commit()
        return cursor.rowcount > 0

    def register_approval(self, *, source: str, source_id: int, user_id: int) -> bool:
        """指定した詠みへの肯定評価(👍 リアクション)を1件記録する。

        Args:
            source: 詠みの由来。"record" または "chain_record"。
            source_id: source に対応するテーブルの id。
            user_id: 肯定評価をしたユーザーの ID。

        Returns:
            新規に記録できた場合 True。同じユーザーが既に評価済みの場合は False。
        """
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO approvals (source, source_id, user_id) VALUES (?, ?, ?)",
                (source, source_id, user_id),
            )
            self._conn.commit()
        return cursor.rowcount > 0

    def remove_approval(self, *, source: str, source_id: int, user_id: int) -> bool:
        """指定した詠みへの肯定評価を取り消す(リアクションの取消に対応する)。

        Returns:
            記録を削除できた場合 True。該当する記録が無かった場合 False。
        """
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM approvals WHERE source = ? AND source_id = ? AND user_id = ?",
                (source, source_id, user_id),
            )
            self._conn.commit()
        return cursor.rowcount > 0

    _PICKABLE_COLUMNS = frozenset({"part1", "part2", "part3", "part4", "part5"})

    def pick_random_part(
        self, *, channel_id: int, column: str, require_tanka: bool = False
    ) -> tuple[str, int] | None:
        """指定チャンネルの records からランダムに1句を選ぶ。

        Args:
            channel_id: 対象チャンネルの ID。
            column: 取得する列名(_PICKABLE_COLUMNS のいずれか)。
            require_tanka: True の場合、part4 が NOT NULL のレコード
                (短歌として検出されたレコード)のみを対象にする。

        Returns:
            (句のテキスト, 投稿者 user_id) のタプル。対象レコードが
            1件も無い場合は None。

        Raises:
            ValueError: column が許可された列名集合に含まれない場合。
        """
        if column not in self._PICKABLE_COLUMNS:
            raise ValueError(f"invalid column: {column!r}")
        # column 自体も NOT NULL 条件に含める: part4/part5 は本来常に両方
        # NULL か両方非 NULL のはずだが、その前提が将来崩れても
        # (句のテキスト, user_id) の非 NULL 保証(戻り値の型)を守るため。
        query = f"SELECT {column}, user_id FROM records WHERE channel_id = ? AND {column} IS NOT NULL"
        params: list[object] = [channel_id]
        if require_tanka:
            query += " AND part4 IS NOT NULL"
        query += " ORDER BY RANDOM() LIMIT 1"
        with self._lock:
            row = self._conn.execute(query, params).fetchone()
        if row is None:
            return None
        return (row[0], row[1])

    def count_records_by_user(
        self, *, channel_id: int, user_id: int, keyword: str | None = None
    ) -> int:
        """指定チャンネル・投稿者の records 件数を数える(delete コマンドのページネーション用)。

        Args:
            channel_id: 対象チャンネルの ID。
            user_id: 対象投稿者の ID。
            keyword: 指定した場合、part1〜part5 のいずれかに部分一致するレコードのみを数える。

        Returns:
            条件に一致する records の件数。
        """
        keyword_clause, keyword_params = _build_keyword_clause(keyword)
        query = (
            "SELECT COUNT(*) FROM records WHERE channel_id = ? AND user_id = ?" + keyword_clause
        )
        params: list[object] = [channel_id, user_id, *keyword_params]
        with self._lock:
            row = self._conn.execute(query, params).fetchone()
        return row[0]

    def list_records_by_user(
        self, *, channel_id: int, user_id: int, keyword: str | None = None,
        limit: int, offset: int,
    ) -> list[RecordSummary]:
        """指定チャンネル・投稿者の records を新しい順に limit/offset でページ取得する。

        Args:
            channel_id: 対象チャンネルの ID。
            user_id: 対象投稿者の ID。
            keyword: 指定した場合、part1〜part5 のいずれかに部分一致するレコードのみを対象にする。
            limit: 取得する最大件数。
            offset: 何件目からを取得するか(0始まり)。

        Returns:
            detected_at の新しい順に並んだ RecordSummary のリスト。
        """
        keyword_clause, keyword_params = _build_keyword_clause(keyword)
        query = "".join((
            "SELECT id, part1, part2, part3, part4, part5, detected_at FROM records "
            "WHERE channel_id = ? AND user_id = ?",
            keyword_clause,
            " ORDER BY detected_at DESC LIMIT ? OFFSET ?",
        ))
        params: list[object] = [channel_id, user_id, *keyword_params, limit, offset]
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [
            RecordSummary(
                id=row[0], part1=row[1], part2=row[2], part3=row[3],
                part4=row[4], part5=row[5], detected_at=row[6],
            )
            for row in rows
        ]

    def delete_record(self, *, record_id: int, user_id: int) -> bool:
        """record_id かつ user_id が一致する records を1件削除する。

        Args:
            record_id: 削除対象の records.id。
            user_id: 削除を要求している投稿者の ID。record_id の行の user_id と
                一致しない場合は削除しない(他人の記録を削除できないようにするため)。

        Returns:
            削除できた(1行 DELETE できた)場合 True。該当行が無かった
            (存在しない、既に削除済み、user_id が一致しない)場合 False。
        """
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM records WHERE id = ? AND user_id = ?", (record_id, user_id),
            )
            self._conn.commit()
        return cursor.rowcount > 0
