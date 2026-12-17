import os
import json
import random
import asyncio
import unicodedata

import discord
from discord.ext import commands
from dotenv import load_dotenv

from database import (
    init_database,
    get_score,
    add_score,
    reset_scores,
    get_leaderboard
)

# ============================================================
# CONFIG
# ============================================================

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

if not TOKEN:
    raise ValueError("❌ Không tìm thấy DISCORD_TOKEN trong file .env")

VOCAB_FILE = "vocab.json"
QUIZ_TIME_LIMIT = 20  # Thời gian đoán cho mỗi từ (giây)
JOIN_TIME_LIMIT = 20  # Thời gian chờ người chơi tham gia (giây)
CORRECT_POINTS = 10   # Điểm thưởng cho mỗi từ đúng
NEXT_ROUND_DELAY = 5  # Thời gian chờ giữa các từ (giây)
TIMER_UPDATE_INTERVAL = 5
ROUND_SELECTION_TIMEOUT = 120


# ============================================================
# LOAD VOCAB
# ============================================================

def load_vocab():
    try:
        with open(VOCAB_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)

        if not isinstance(data, list):
            raise ValueError("vocab.json phải là một danh sách.")

        words = [
            str(word).strip()
            for word in data
            if str(word).strip()
        ]
        return words

    except FileNotFoundError:
        print(f"❌ Không tìm thấy file {VOCAB_FILE}")
        return []
    except json.JSONDecodeError:
        print(f"❌ File {VOCAB_FILE} không đúng định dạng JSON.")
        return []


vocab = load_vocab()


# ============================================================
# DISCORD INTENTS & BOT SETUP
# ============================================================

intents = discord.Intents.default()
intents.message_content = True

# Thiết lập prefix là 'w' hoặc 'W' (ví dụ: wstart, wdiem, wtop, wstop)
bot = commands.Bot(
    command_prefix=["w", "W"],
    intents=intents,
    case_insensitive=True,
    help_command=None
)


# ============================================================
# GAME STATE
# ============================================================

# Quản lý trạng thái game đang chạy ở từng channel (channel_id -> True/False)
active_games = {}
used_words = {}


def get_score_scope(ctx):
    return ctx.guild.id if ctx.guild is not None else ctx.channel.id


def get_unique_vocab():
    unique_words = {}
    for word in vocab:
        normalized = normalize_text(word)
        if normalized:
            unique_words.setdefault(normalized, word)
    return list(unique_words.values())


# ============================================================
# TEXT NORMALIZATION & SHUFFLE
# ============================================================

def normalize_text(text):
    text = text.strip().lower()
    text = unicodedata.normalize("NFC", text)
    text = " ".join(text.split())
    return text


def shuffle_word(word):
    word = unicodedata.normalize("NFC", word)
    letters = [char for char in word if not char.isspace()]
    
    # Đảm bảo từ xáo trộn không bị trùng hoàn toàn với từ gốc
    if len(letters) > 2:
        original = letters.copy()
        while letters == original:
            random.shuffle(letters)
    else:
        random.shuffle(letters)

    return letters


def format_shuffled_letters(letters):
    return " / ".join(letters)


def build_quiz_embed(shuffled_display, remaining_seconds):
    remaining_seconds = max(0, int(remaining_seconds))
    timer_color = discord.Color.red() if remaining_seconds <= 5 else discord.Color.blurple()

    embed = discord.Embed(
        title="🔤 ĐOÁN TỪ XÁO TRỘN",
        description="Sắp xếp các chữ cái để tìm ra từ bí mật!",
        color=timer_color
    )
    embed.add_field(
        name="🧩 Các chữ cái",
        value=f"```text\n{shuffled_display}\n```",
        inline=False
    )
    embed.add_field(
        name="⏳ THỜI GIAN CÒN LẠI",
        value=f"# **{remaining_seconds} GIÂY**",
        inline=True
    )
    embed.add_field(
        name="⭐ PHẦN THƯỞNG",
        value=f"**+{CORRECT_POINTS} điểm**",
        inline=True
    )
    embed.set_footer(text="Gõ đáp án vào chat • Sai được đoán lại cho đến khi hết giờ")
    return embed


async def update_quiz_timer(message, shuffled_display, end_time):
    try:
        while True:
            remaining_seconds = max(0, int(end_time - asyncio.get_event_loop().time() + 0.999))
            await message.edit(
                embed=build_quiz_embed(
                    shuffled_display,
                    remaining_seconds
                )
            )

            if remaining_seconds <= 0:
                break

            await asyncio.sleep(min(TIMER_UPDATE_INTERVAL, remaining_seconds))
    except asyncio.CancelledError:
        pass


class RoundCountModal(discord.ui.Modal):
    def __init__(self, parent_view):
        super().__init__(title="Chọn số từ trong ván")
        self.parent_view = parent_view
        self.round_count = discord.ui.TextInput(
            label=f"Số từ (1–{parent_view.max_rounds})",
            placeholder="Ví dụ: 25",
            min_length=1,
            max_length=6
        )
        self.add_item(self.round_count)

    async def on_submit(self, interaction):
        if self.parent_view.done.is_set():
            await interaction.response.send_message(
                "Lựa chọn này đã hết hạn. Hãy bắt đầu ván mới.",
                ephemeral=True
            )
            return

        try:
            count = int(self.round_count.value.strip())
        except ValueError:
            await interaction.response.send_message(
                "Vui lòng nhập một số nguyên.",
                ephemeral=True
            )
            return

        if not 1 <= count <= self.parent_view.max_rounds:
            await interaction.response.send_message(
                f"Nhập số từ 1 đến {self.parent_view.max_rounds}.",
                ephemeral=True
            )
            return

        await interaction.response.send_message(
            f"Đã chọn **{count} từ**.",
            ephemeral=True
        )
        await self.parent_view.complete_selection(count)


class RoundCountView(discord.ui.View):
    def __init__(self, ctx, max_rounds):
        super().__init__(timeout=ROUND_SELECTION_TIMEOUT)
        self.ctx = ctx
        self.max_rounds = max_rounds
        self.selected_rounds = None
        self.message = None
        self.done = asyncio.Event()

        for count in (10, 20, 30, 40, 50):
            if count <= max_rounds:
                button = discord.ui.Button(
                    label=str(count),
                    style=discord.ButtonStyle.primary
                )
                button.callback = self.make_preset_callback(count)
                self.add_item(button)

        custom_button = discord.ui.Button(
            label="Nhập số khác",
            style=discord.ButtonStyle.secondary,
            row=1
        )
        custom_button.callback = self.custom_button_callback
        self.add_item(custom_button)

    def make_preset_callback(self, count):
        async def callback(interaction):
            await self.complete_selection(count, interaction)
        return callback

    async def interaction_check(self, interaction):
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "Chỉ người tạo ván mới được chọn số từ.",
                ephemeral=True
            )
            return False
        return True

    async def custom_button_callback(self, interaction):
        await interaction.response.send_modal(RoundCountModal(self))

    async def complete_selection(self, count, interaction=None):
        if self.done.is_set():
            return

        self.selected_rounds = count
        for item in self.children:
            item.disabled = True

        if interaction is not None:
            await interaction.response.edit_message(
                content=f"Đã chọn **{count} từ**. Tiếp theo, chọn chế độ chơi.",
                embed=None,
                view=self
            )
        elif self.message is not None:
            try:
                await self.message.edit(
                    content=f"Đã chọn **{count} từ**. Tiếp theo, chọn chế độ chơi.",
                    embed=None,
                    view=self
                )
            except (discord.NotFound, discord.HTTPException):
                pass

        self.done.set()
        self.stop()

    async def on_timeout(self):
        self.done.set()
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(
                    content="Hết thời gian chọn số từ. Hãy bắt đầu ván mới.",
                    view=self
                )
            except (discord.NotFound, discord.HTTPException):
                pass


class GameSetupView(discord.ui.View):
    def __init__(self, ctx):
        super().__init__(timeout=None)
        self.ctx = ctx
        self.mode = None
        self.players = {ctx.author.id: ctx.author.display_name}
        self.message = None
        self.join_deadline = asyncio.get_event_loop().time() + JOIN_TIME_LIMIT
        self.selection_timer_task = None
        self.join_timer_task = None
        self.finished = asyncio.Event()

    def start_selection_timer(self):
        self.selection_timer_task = asyncio.create_task(
            self.wait_for_mode_selection()
        )

    async def wait_for_mode_selection(self):
        await asyncio.sleep(JOIN_TIME_LIMIT)
        if self.mode is not None or self.message is None:
            return

        self.disable_all()
        try:
            await self.message.edit(
                embed=discord.Embed(
                    title="⏱️ HẾT THỜI GIAN CHỌN CHẾ ĐỘ",
                    description="Ván chơi đã hủy vì chưa chọn chế độ.",
                    color=discord.Color.red()
                ),
                view=self
            )
        except (discord.NotFound, discord.HTTPException):
            pass
        self.finished.set()
        self.stop()

    def setup_embed(self, remaining_seconds=None):
        remaining_seconds = remaining_seconds if remaining_seconds is not None else JOIN_TIME_LIMIT
        if self.mode == "friends":
            player_lines = "\n".join(
                f"• {name}" for name in self.players.values()
            )
            description = (
                "👥 **Chế độ chơi với bạn bè**\n"
                f"Bấm **Tham gia** trong **{remaining_seconds} giây**.\n\n"
                f"**Người chơi ({len(self.players)}):**\n{player_lines}"
            )
            color = discord.Color.green()
        else:
            description = (
                "🎮 **Bạn muốn chơi như thế nào?**\n\n"
                "👤 Một mình: chỉ bạn được trả lời.\n"
                "👥 Với bạn bè: mở phòng chờ để mọi người tham gia."
            )
            color = discord.Color.blurple()

        return discord.Embed(
            title="🎯 THIẾT LẬP VÁN CHƠI",
            description=description,
            color=color
        )

    async def update_join_timer(self):
        try:
            while self.mode == "friends" and self.message is not None:
                remaining_seconds = max(0, int(self.join_deadline - asyncio.get_event_loop().time() + 0.999))
                if remaining_seconds <= 0:
                    self.disable_all()
                    await self.message.edit(
                        embed=discord.Embed(
                            title="⏱️ HẾT THỜI GIAN THAM GIA",
                            description=(
                                f"Phòng chờ đã đóng. Có **{len(self.players)} người chơi**."
                            ),
                            color=discord.Color.red()
                        ),
                        view=self
                    )
                    self.finished.set()
                    self.stop()
                    break

                await self.message.edit(
                    embed=self.setup_embed(remaining_seconds),
                    view=self
                )

                await asyncio.sleep(min(TIMER_UPDATE_INTERVAL, remaining_seconds))
        except asyncio.CancelledError:
            pass
        except (discord.NotFound, discord.HTTPException):
            self.finished.set()
            self.stop()

    def cancel_selection_timer(self):
        if self.selection_timer_task is not None and not self.selection_timer_task.done():
            self.selection_timer_task.cancel()

    def cancel_join_timer(self):
        if self.join_timer_task is not None and not self.join_timer_task.done():
            self.join_timer_task.cancel()

    def disable_all(self):
        for item in self.children:
            item.disabled = True

    async def interaction_check(self, interaction):
        if interaction.channel_id != self.ctx.channel.id:
            await interaction.response.send_message(
                "⚠️ Ván chơi này ở kênh khác.",
                ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Một mình", emoji="👤", style=discord.ButtonStyle.primary)
    async def solo_button(self, interaction, button):
        if self.mode is not None and self.mode != "solo":
            await interaction.response.send_message(
                "⚠️ Chế độ chơi với bạn bè đã được chọn.",
                ephemeral=True
            )
            return
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "⚠️ Chỉ người tạo ván mới được chọn chế độ chơi.",
                ephemeral=True
            )
            return

        self.mode = "solo"
        self.cancel_selection_timer()
        self.cancel_join_timer()
        self.disable_all()
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="👤 CHẾ ĐỘ MỘT MÌNH",
                description="Ván chơi sẽ bắt đầu ngay!",
                color=discord.Color.green()
            ),
            view=self
        )
        self.finished.set()
        self.stop()

    @discord.ui.button(label="Chơi với bạn bè", emoji="👥", style=discord.ButtonStyle.success)
    async def friends_button(self, interaction, button):
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "⚠️ Chỉ người tạo ván mới được chọn chế độ chơi.",
                ephemeral=True
            )
            return

        self.mode = "friends"
        self.cancel_selection_timer()
        self.solo_button.disabled = True
        self.friends_button.disabled = True
        self.join_button.disabled = False
        self.join_deadline = asyncio.get_event_loop().time() + JOIN_TIME_LIMIT
        await interaction.response.edit_message(
            embed=self.setup_embed(JOIN_TIME_LIMIT),
            view=self
        )
        if self.join_timer_task is None or self.join_timer_task.done():
            self.join_timer_task = asyncio.create_task(self.update_join_timer())

    @discord.ui.button(label="Tham gia", emoji="✅", style=discord.ButtonStyle.secondary, disabled=True)
    async def join_button(self, interaction, button):
        if self.mode != "friends":
            await interaction.response.send_message(
                "⚠️ Hãy chọn chế độ chơi với bạn bè trước.",
                ephemeral=True
            )
            return

        if interaction.user.id not in self.players:
            self.players[interaction.user.id] = interaction.user.display_name
            self.join_deadline = asyncio.get_event_loop().time() + JOIN_TIME_LIMIT

        await interaction.response.edit_message(
            embed=self.setup_embed(max(0, int(self.join_deadline - asyncio.get_event_loop().time() + 0.999))),
            view=self
        )

    async def on_timeout(self):
        self.cancel_selection_timer()
        self.cancel_join_timer()


# ============================================================
# BOT READY
# ============================================================

@bot.event
async def on_ready():
    init_database()
    print(f"🤖 Bot đã đăng nhập: {bot.user}")
    print(f"📚 Đã tải {len(vocab)} từ vựng.")
    print("🚀 Các lệnh khả dụng: wstart, wdiem, wtop, wstop")


# ============================================================
# COMMANDS
# ============================================================

@bot.command(name="start")
async def start_game(ctx):
    channel_id = ctx.channel.id
    score_scope = get_score_scope(ctx)

    if active_games.get(channel_id, False):
        await ctx.send("⚠️ Game đang chạy trong kênh này rồi! Gõ `wstop` để dừng.")
        return

    if not vocab:
        await ctx.send("❌ Chưa có từ vựng trong file vocab.json.")
        return

    unique_vocab = get_unique_vocab()
    if not unique_vocab:
        await ctx.send("❌ Không có từ hợp lệ trong file vocab.json.")
        return

    round_count_view = RoundCountView(ctx, len(unique_vocab))
    available_presets = [
        str(count) for count in (10, 20, 30, 40, 50)
        if count <= len(unique_vocab)
    ]
    preset_text = (
        ", ".join(available_presets)
        if available_presets
        else "chọn số tùy chỉnh"
    )
    round_count_message = await ctx.send(
        embed=discord.Embed(
            title="🔢 CHỌN SỐ TỪ",
            description=(
                f"Bạn muốn đoán bao nhiêu từ trong ván này?\n"
                f"Chọn {preset_text} hoặc nhập số từ 1 đến **{len(unique_vocab)}**."
            ),
            color=discord.Color.blurple()
        ),
        view=round_count_view
    )
    round_count_view.message = round_count_message
    await round_count_view.done.wait()

    if round_count_view.selected_rounds is None:
        await ctx.send("⚠️ Chưa chọn số từ. Ván chơi đã hủy.")
        return

    round_limit = round_count_view.selected_rounds

    setup_view = GameSetupView(ctx)
    setup_message = await ctx.send(
        embed=setup_view.setup_embed(),
        view=setup_view
    )
    setup_view.message = setup_message
    setup_view.start_selection_timer()
    await setup_view.finished.wait()

    if setup_view.mode is None:
        await ctx.send("⚠️ Chưa chọn chế độ chơi. Ván chơi đã hủy.")
        return

    reset_scores(score_scope)
    active_games[channel_id] = True
    used_words[channel_id] = set()
    player_ids = set(setup_view.players)
    await ctx.send("🎮 **BẮT ĐẦU GAME ĐOÁN TỪ LIÊN TỤC!**\n👉 Gõ `wstop` bất kỳ lúc nào để dừng game.")

    # Vòng lặp game tự động cho kênh
    game_completed = False
    while active_games.get(channel_id, False):
        remaining_words = [
            word for word in unique_vocab
            if normalize_text(word) not in used_words[channel_id]
        ]

        if not remaining_words:
            game_completed = True
            break

        answer = random.choice(remaining_words)
        answer = unicodedata.normalize("NFC", answer.strip())
        used_words[channel_id].add(normalize_text(answer))

        shuffled_letters = shuffle_word(answer)
        shuffled_display = format_shuffled_letters(shuffled_letters)

        end_time = asyncio.get_event_loop().time() + QUIZ_TIME_LIMIT
        round_number = len(used_words[channel_id])
        question_message = await ctx.send(
            embed=build_quiz_embed(
                shuffled_display,
                QUIZ_TIME_LIMIT
            )
        )
        timer_task = asyncio.create_task(
            update_quiz_timer(
                question_message,
                shuffled_display,
                end_time
            )
        )
        is_correct = False
        warned_user_ids = set()

        # Vòng lặp nhận câu trả lời liên tục trong 20s
        while asyncio.get_event_loop().time() < end_time:
            if not active_games.get(channel_id, False):
                break

            remaining_time = end_time - asyncio.get_event_loop().time()
            if remaining_time <= 0:
                break

            try:
                def check(msg):
                    return (
                        msg.channel.id == channel_id
                        and not msg.author.bot
                    )

                msg = await bot.wait_for("message", timeout=remaining_time, check=check)

                if msg.author.id not in player_ids:
                    if msg.author.id not in warned_user_ids:
                        if setup_view.mode == "solo":
                            warning = discord.Embed(
                                title="⛔ VÁN NÀY ĐANG CHƠI MỘT MÌNH",
                                description=(
                                    f"{msg.author.mention}, **{ctx.author.display_name}** "
                                    "đang chơi chế độ một mình. Bạn không thể trả lời ván này."
                                ),
                                color=discord.Color.red()
                            )
                        else:
                            warning = discord.Embed(
                                title="⛔ BẠN CHƯA THAM GIA VÁN",
                                description=(
                                    f"{msg.author.mention}, bạn không có trong danh sách người chơi "
                                    "nên không thể trả lời ván này."
                                ),
                                color=discord.Color.red()
                            )
                        await ctx.send(embed=warning)
                        warned_user_ids.add(msg.author.id)
                    continue

                # Nếu người chơi gõ wstop
                if msg.content.strip().lower() == "wstop":
                    break

                user_ans = normalize_text(msg.content)
                correct_ans = normalize_text(answer)

                if user_ans == correct_ans:
                    add_score(
                        score_scope,
                        msg.author.id,
                        msg.author.display_name,
                        CORRECT_POINTS
                    )
                    new_score = get_score(score_scope, msg.author.id)

                    embed_win = discord.Embed(
                        title=f"🎉 ĐÁP ÁN ĐÚNG: {answer}",
                        color=discord.Color.green()
                    )
                    embed_win.description = (
                        f"**{msg.author.mention}** đã trả lời chính xác từ này."
                    )
                    embed_win.add_field(
                        name="⭐ ĐIỂM NHẬN ĐƯỢC",
                        value=f"**+{CORRECT_POINTS} điểm**",
                        inline=True
                    )
                    embed_win.add_field(
                        name="🏆 TỔNG ĐIỂM",
                        value=f"**{new_score} điểm**",
                        inline=True
                    )
                    embed_win.set_footer(text="Câu trả lời chính xác")
                    await ctx.send(embed=embed_win)
                    is_correct = True
                    break
                else:
                    # Thả icon ❌ vào tin nhắn đoán sai
                    try:
                        await msg.add_reaction("❌")
                    except Exception:
                        pass

            except asyncio.TimeoutError:
                break

        timer_task.cancel()
        await timer_task

        # Nếu nhận lệnh dừng trong lúc chờ
        if not active_games.get(channel_id, False):
            break

        # Nếu hết 15s mà không ai đoán đúng
        if not is_correct:
            embed_timeout = discord.Embed(
                title=f"⏰ ĐÁP ÁN LÀ: {answer}",
                color=discord.Color.red()
            )
            embed_timeout.description = "Hết giờ! Đây là đáp án của từ vừa rồi."
            embed_timeout.add_field(
                name="⏱️ THỜI GIAN",
                value=f"# **0 / {QUIZ_TIME_LIMIT} GIÂY**",
                inline=True
            )
            embed_timeout.set_footer(text="Thời gian đã kết thúc • Hãy chuẩn bị cho từ tiếp theo")
            await ctx.send(embed=embed_timeout)

        if len(used_words[channel_id]) >= round_limit:
            game_completed = True
            await send_game_leaderboard(
                ctx,
                score_scope,
                setup_view.players
            )
            break

        # Cập nhật trực tiếp thời gian chờ trước câu tiếp theo
        countdown_message = await ctx.send(
            f"⏳ Từ mới sẽ bắt đầu sau **{NEXT_ROUND_DELAY} giây**..."
        )

        for remaining_seconds in range(NEXT_ROUND_DELAY, 0, -1):
            if not active_games.get(channel_id, False):
                break

            await countdown_message.edit(
                content=f"⏳ Từ mới sẽ bắt đầu sau **{remaining_seconds} giây**..."
            )
            await asyncio.sleep(1)

    active_games[channel_id] = False
    used_words.pop(channel_id, None)

    if game_completed:
        await ctx.send(f"🏁 Đã hoàn thành ván **{round_limit} từ**!")
    else:
        await ctx.send("🛑 Game đã dừng hoàn toàn.")


@bot.command(name="stop")
async def stop_game(ctx):
    channel_id = ctx.channel.id
    if active_games.get(channel_id, False):
        active_games[channel_id] = False
        await ctx.send("🛑 Đã nhận lệnh dừng game!")
    else:
        await ctx.send("⚠️ Hiện không có game nào đang chạy trong kênh này.")


@bot.command(name="diem")
async def score_command(ctx):
    score = get_score(get_score_scope(ctx), ctx.author.id)
    embed = discord.Embed(
        title="🏆 ĐIỂM CỦA BẠN",
        color=discord.Color.green()
    )
    embed.description = f"{ctx.author.mention}\n\n⭐ **{score} điểm**"
    await ctx.send(embed=embed)


@bot.command(name="top")
async def leaderboard_command(ctx):
    await send_leaderboard(ctx)


async def send_leaderboard(ctx):
    leaderboard = get_leaderboard(get_score_scope(ctx), 10)

    if not leaderboard:
        await ctx.send("📊 Chưa có ai có điểm.")
        return

    embed = discord.Embed(
        title="🏆 BẢNG XẾP HẠNG",
        color=discord.Color.gold()
    )

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = []

    for index, (username, score) in enumerate(leaderboard, start=1):
        prefix = medals.get(index, f"**{index}.**")
        lines.append(f"{prefix} **{username}** — ⭐ {score}")

    embed.description = "\n".join(lines)
    embed.set_footer(text="Top 10 người chơi")
    await ctx.send(embed=embed)


async def send_game_leaderboard(ctx, score_scope, players):
    results = [
        (name, get_score(score_scope, user_id))
        for user_id, name in players.items()
    ]
    results.sort(key=lambda result: result[1], reverse=True)

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [
        f"{medals.get(index, f'**{index}.**')} **{name}** — ⭐ {score}"
        for index, (name, score) in enumerate(results[:10], start=1)
    ]
    if len(results) > 10:
        lines.append(f"… và {len(results) - 10} người chơi khác")

    embed = discord.Embed(
        title="🏆 KẾT QUẢ VÁN ĐẤU",
        description="\n".join(lines),
        color=discord.Color.gold()
    )
    completed_count = len(used_words.get(ctx.channel.id, ()))
    embed.set_footer(
        text=f"Đã hoàn thành {completed_count} từ"
    )
    await ctx.send(embed=embed)


# ============================================================
# START BOT
# ============================================================

bot.run(TOKEN)
