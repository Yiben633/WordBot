import sqlite3


DB_NAME = "scores.db"


# ============================================================
# CONNECTION
# ============================================================

def get_connection():
    return sqlite3.connect(
        DB_NAME
    )


# ============================================================
# INIT DATABASE
# ============================================================

def init_database():

    conn = get_connection()

    cursor = conn.cursor()

    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='scores'")
    if cursor.fetchone() is not None:
        cursor.execute("PRAGMA table_info(scores)")
        columns = {row[1] for row in cursor.fetchall()}
        if "guild_id" not in columns:
            cursor.execute("ALTER TABLE scores RENAME TO scores_legacy")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS scores (
            guild_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            username TEXT NOT NULL,
            score INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id)
        )
    """)

    conn.commit()

    conn.close()


# ============================================================
# GET SCORE
# ============================================================

def get_score(guild_id, user_id):

    conn = get_connection()

    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT score
        FROM scores
        WHERE guild_id = ? AND user_id = ?
        """,
        (
            str(guild_id),
            str(user_id),
        )
    )

    result = cursor.fetchone()

    conn.close()

    if result is None:
        return 0

    return result[0]


# ============================================================
# ADD SCORE
# ============================================================

def add_score(
    guild_id,
    user_id,
    username,
    points
):

    conn = get_connection()

    cursor = conn.cursor()

    cursor.execute(
        """
        INSERT INTO scores (
            guild_id,
            user_id,
            username,
            score
        )
        VALUES (?, ?, ?, ?)

        ON CONFLICT(guild_id, user_id)
        DO UPDATE SET
            username = excluded.username,
            score = scores.score + excluded.score
        """,
        (
            str(guild_id),
            str(user_id),
            username,
            points
        )
    )

    conn.commit()

    conn.close()


# ============================================================
# RESET SCORES
# ============================================================

def reset_scores(guild_id):

    conn = get_connection()

    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM scores WHERE guild_id = ?",
        (str(guild_id),)
    )

    conn.commit()
    conn.close()


# ============================================================
# LEADERBOARD
# ============================================================

def get_leaderboard(
    guild_id,
    limit=10
):

    conn = get_connection()

    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT
            username,
            score
        FROM scores
        WHERE guild_id = ?
        ORDER BY score DESC
        LIMIT ?
        """,
        (
            str(guild_id),
            limit,
        )
    )

    results = cursor.fetchall()

    conn.close()

    return results