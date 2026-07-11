import discord
from discord import app_commands
from discord.ext import commands
import random
import json
import os
import asyncio
import traceback
from dotenv import load_dotenv

# --- Setup ---
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix=commands.when_mentioned_or(','), intents=intents, help_command=None)
load_dotenv()

OWNER_ID = 1107313552068456500
SUPPORT_SERVER_ID = 1322317539266658344
SUPPORT_SERVER_INVITE = "https://discord.gg/Mzx2Ufe7fg"

# Set this to your main logging channel ID once it is created.
MAIN_LOG_CHANNEL_ID = None  # e.g. 123456789012345678

# These guild IDs get slash commands synced immediately instead of waiting for global propagation.
GUILD_COMMAND_SYNC_IDS = [
    1322317539266658344,
    1299351564988711004,
    1131140834260177047,
    1503441963675029544,
]

BOT_NAME = "Villain"

STATS_FILE = "stats.json"
ADMINS_FILE = "admins.json"
ADMIN_IDS = set()

active_fighters = {}  # Tracks {user_id: DuelView_Instance} for force-canceling
pending_cancellations = {}  # {match_key: task} for pending owner decisions
active_games = {}  # Tracks any game instance by a game id or message id
player_game = {}  # Tracks user_id -> game type string (duel, rps, rr, uno)
rr_lobbies = {}  # Tracks guild_id -> {lobby_id: lobby_data}
uno_pending_color = {}  # user_id -> {'game': UnoGame, 'index': int}

GAME_DUEL = 'duel'
GAME_RPS = 'rps'
GAME_RR = 'rr'
GAME_UNO = 'uno'
GAME_MAFIA = 'mafia'

GAMES_STATE_FILE = 'games_state.json'

# Mafia lobbies and active games
mafia_lobbies = {}  # Tracks guild_id -> {lobby_id: lobby_data}
active_mafia_games = {}  # Tracks game_id -> MafiaGame instance
# Legacy UNO support (not in active command set)
active_uno_games = {}

# --- Data Persistence ---

def load_stats():
    if os.path.exists(STATS_FILE):
        try:
            with open(STATS_FILE, "r") as f:
                return json.load(f)
        except:
            return {}
    return {}

def save_stats():
    with open(STATS_FILE, "w") as f:
        json.dump(stats, f, indent=4)


def save_lobbies_state():
    payload = {
        'rr_lobbies': {
            str(gid): {lid: {'host': data['host'], 'host_name': data.get('host_name',''), 'players': [p.id for p in data.get('players', [])]}
                        for lid, data in lobbies.items()}
            for gid, lobbies in rr_lobbies.items()
        },
        'mafia_lobbies': {
            str(gid): {lid: {'host': data['host'], 'host_name': data.get('host_name',''), 'players': [p.id for p in data.get('players', [])]}
                        for lid, data in lobbies.items()}
            for gid, lobbies in mafia_lobbies.items()
        }
    }
    with open(GAMES_STATE_FILE, 'w') as f:
        json.dump(payload, f, indent=4)


def load_lobbies_state():
    if os.path.exists(GAMES_STATE_FILE):
        try:
            with open(GAMES_STATE_FILE, 'r') as f:
                payload = json.load(f)
            # do not restore to avoid stale game references; just clear and log
            if 'rr_lobbies' in payload or 'mafia_lobbies' in payload:
                # active games terminated on restart
                print('Restoring lobby state on startup: clearing stale RR/Mafia lobbies')
        except Exception:
            pass


load_lobbies_state()

def load_admins():
    if os.path.exists(ADMINS_FILE):
        try:
            with open(ADMINS_FILE, "r") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return set(int(x) for x in data)
        except Exception:
            pass
    return {OWNER_ID}


def save_admins():
    with open(ADMINS_FILE, "w") as f:
        json.dump(sorted(list(ADMIN_IDS)), f, indent=4)


def is_admin(user_id):
    return user_id in ADMIN_IDS


class InteractionContext:
    def __init__(self, interaction: discord.Interaction):
        self.interaction = interaction
        self.guild = interaction.guild
        self.author = interaction.user
        self.channel = interaction.channel

    async def send(self, content=None, embed=None, view=None, **kwargs):
        return await self.interaction.followup.send(content=content, embed=embed, view=view, **kwargs)


async def send_bot_log(content: str = None, embed: discord.Embed = None, mention_owner: bool = False):
    if MAIN_LOG_CHANNEL_ID:
        channel = bot.get_channel(MAIN_LOG_CHANNEL_ID)
        if channel is None:
            try:
                channel = await bot.fetch_channel(MAIN_LOG_CHANNEL_ID)
            except Exception:
                channel = None
        if channel is not None:
            try:
                await channel.send(content=content, embed=embed)
                return
            except Exception:
                pass
    if mention_owner:
        owner = bot.get_user(OWNER_ID) or await bot.fetch_user(OWNER_ID)
        if owner:
            try:
                await owner.send(content=content, embed=embed)
                return
            except Exception:
                pass
    print(f"[Villain Log] {content}")


COMMAND_HELP = {
    'duel': 'Challenge someone to a 1v1 duel. Example: `/duel opponent:@user`.',
    'rps': 'Start a Rock-Paper-Scissors match (RPS). Example: `/rps opponent:@user`.',
    'rr': 'Russian Roulette commands (RR): create, join, leave, start, status. Use `/info command:rr` for details.',
    'mafia': 'Mafia lobby commands and threaded gameplay. Use `/info command:mafia` for details.',
    'cancel': 'Cancel your active duel and auto-resolve it with built-in rules.',
    'force_cancel': 'Owner/admin only command to terminate a user game immediately.',
    'stats_check': 'Show a player\'s stats and streaks. Use `/stats_check member:@user`.',
    'leaderboard': 'View top performers by category. Options: overall, duel, rps, rr, level.',
    'streaks': 'Show the highest streaks across all players.',
    'lobby': 'Show open RR and Mafia lobbies in this server.',
    'info': 'Show detailed help for one or more commands. Example: `/info command:duel`.',
    'help': 'Show the Villain help menu. Use `/help` or `/help topic` for category help.',
}


def format_info_text(command_input: str):
    raw = command_input.strip().lower()
    if raw.startswith('commands:'):
        raw = raw.split(':', 1)[1]
    elif raw.startswith('command:'):
        raw = raw.split(':', 1)[1]

    keys = [k.strip() for k in raw.replace(',', ' ').split() if k.strip()]
    if not keys:
        return None

    lines = []
    for key in keys:
        if key in COMMAND_HELP:
            lines.append(f"**{key}**: {COMMAND_HELP[key]}")
        else:
            lines.append(f"**{key}**: No detailed help available.")
    return "\n".join(lines)


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")
    for guild_id in GUILD_COMMAND_SYNC_IDS:
        guild = discord.Object(id=guild_id)
        try:
            await bot.tree.sync(guild=guild)
            print(f"Synced slash commands for guild {guild_id}")
        except Exception as e:
            print(f"Failed to sync commands for guild {guild_id}: {e}")

    try:
        await bot.tree.sync()
        print("Synced global slash commands")
    except Exception as e:
        print(f"Failed global command sync: {e}")


stats = load_stats()
ADMIN_IDS = load_admins()
ADMIN_IDS.add(OWNER_ID)
save_admins()


class BaseGame:
    def __init__(self, guild_id, channel, host):
        self.guild_id = guild_id
        self.channel = channel
        self.host = host
        self.players = []
        self.started = False

    def add_player(self, player):
        if player in self.players:
            return False
        self.players.append(player)
        return True

    def remove_player(self, player):
        if player in self.players:
            self.players.remove(player)
            return True
        return False


class UnoGame(BaseGame):
    CARD_COLORS = ['Red', 'Green', 'Blue', 'Yellow']
    CARD_NUMBERS = [str(i) for i in range(0, 10)]
    ACTIONS = ['Skip', 'Reverse', 'Draw2']
    WILD_CARDS = ['Wild', 'Wild Draw4']

    def __init__(self, guild_id, channel, host, lobby_id):
        super().__init__(guild_id, channel, host)
        self.lobby_id = lobby_id
        self.deck = []
        self.discard = []
        self.hands = {}  # user_id -> list[str]
        self.direction = 1
        self.current_index = 0
        self.last_action_time = asyncio.get_event_loop().time()
        self.notified = False
        self.uno_called = set()
        self.status_message = None
        self.game_task = None

    def build_deck(self):
        self.deck = []
        for color in UnoGame.CARD_COLORS:
            self.deck.append(f"{color} 0")
            for num in range(1, 10):
                self.deck.append(f"{color} {num}")
                self.deck.append(f"{color} {num}")
            for action in UnoGame.ACTIONS:
                self.deck.append(f"{color} {action}")
                self.deck.append(f"{color} {action}")
        for wild in UnoGame.WILD_CARDS:
            for _ in range(4):
                self.deck.append(wild)

    def shuffle_deck(self):
        # Fisher-Yates shuffle
        for i in range(len(self.deck) - 1, 0, -1):
            j = random.randint(0, i)
            self.deck[i], self.deck[j] = self.deck[j], self.deck[i]

    async def send_hand_dm(self, player):
        try:
            emb = self.hand_embed(player.id)
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label='Dismiss', style=discord.ButtonStyle.secondary, custom_id=f'dismiss-hand-{player.id}'))
            msg = await player.send(embed=emb, view=view)
            # button handler outside can't capture by custom_id; use on_button callback by command (not available), so we ignore explicit removal.
            return msg
        except Exception:
            return None

    def draw(self, player_id, count=1):
        self._replenish_deck_if_needed(count)
        hand = self.hands.setdefault(str(player_id), [])
        drawn = []
        for _ in range(count):
            if not self.deck:
                break
            card = self.deck.pop()
            hand.append(card)
            drawn.append(card)
        return drawn

    def _replenish_deck_if_needed(self, count=1):
        if len(self.deck) < count:
            if len(self.discard) <= 1:
                return
            top = self.discard.pop()
            self.deck = self.discard[:]
            self.discard = [top]
            self.shuffle_deck()

    def start(self):
        if self.started or len(self.players) < 2:
            return False
        self.started = True
        self.build_deck()
        self.shuffle_deck()

        for player in self.players:
            self.hands[str(player.id)] = []
            self.draw(player.id, 7)

        # initial top card
        while True:
            top = self.deck.pop()
            if top in UnoGame.WILD_CARDS:
                self.deck.insert(0, top)
                self.shuffle_deck()
                continue
            self.discard.append(top)
            break

        self.current_index = 0
        self.last_action_time = asyncio.get_event_loop().time()
        return True

    def current_player(self):
        if not self.players:
            return None
        return self.players[self.current_index % len(self.players)]

    def advance_turn(self, steps=1):
        self.current_index = (self.current_index + steps * self.direction) % len(self.players)
        self.last_action_time = asyncio.get_event_loop().time()
        self.notified = False

    def can_play_card(self, player_id, card):
        top = self.discard[-1]
        if card in UnoGame.WILD_CARDS:
            return True
        top_parts = top.split(' ', 1)
        card_parts = card.split(' ', 1)
        if len(card_parts) < 2:
            return False
        color, value = card_parts[0], card_parts[1]
        top_color = top_parts[0] if len(top_parts) > 1 else ''
        top_value = top_parts[1] if len(top_parts) > 1 else ''
        if color == top_color or value == top_value:
            return True
        # Enforce Wild Draw4 legality
        if card == 'Wild Draw4':
            hand = self.hands.get(str(player_id), [])
            if any(c.startswith(top_color + ' ') for c in hand if c not in UnoGame.WILD_CARDS):
                return False
            return True
        return False

    async def play_card(self, player, card_index, chosen_color=None):
        pid = str(player.id)
        if self.current_player().id != player.id:
            await self.channel.send(f"⛔ {player.mention}, it is not your turn.")
            return False

        hand = self.hands.get(pid, [])
        if card_index < 0 or card_index >= len(hand):
            await self.channel.send(f"⛔ {player.mention}, invalid card index.")
            return False

        card = hand[card_index]
        if not self.can_play_card(pid, card):
            await self.channel.send(f"⛔ {player.mention}, you cannot play {card} on {self.discard[-1]}.")
            return False

        hand.pop(card_index)
        self.discard.append(card)

        self.uno_called.discard(player.id)

        if len(hand) == 1 and player.id not in self.uno_called:
            self.channel.send(f"⚠️ {player.mention} has UNO but did not call it yet!")

        # handle special cards
        if card.endswith('Skip'):
            self.advance_turn(2)
        elif card.endswith('Reverse'):
            if len(self.players) == 2:
                self.advance_turn(2)
            else:
                self.direction *= -1
                self.advance_turn(1)
        elif card.endswith('Draw2'):
            self.advance_turn(1)
            nxt = self.current_player()
            self.draw(nxt.id, 2)
            await nxt.send(f"📦 You drew 2 cards from Draw2.")
            self.advance_turn(1)
        elif card == 'Wild Draw4':
            if not chosen_color:
                await player.send("Please choose a color with `/uno color <red|green|blue|yellow>`.")
                return True
            self.discard[-1] = f"{chosen_color} Wild Draw4"
            self.advance_turn(1)
            nxt = self.current_player()
            self.draw(nxt.id, 4)
            await nxt.send(f"📦 You drew 4 cards from Wild Draw4.")
            self.advance_turn(1)
        elif card == 'Wild':
            if not chosen_color:
                await player.send("Please choose a color with `/uno color <red|green|blue|yellow>`.")
                return True
            self.discard[-1] = f"{chosen_color} Wild"
            self.advance_turn(1)
        else:
            self.advance_turn(1)

        if len(hand) == 0:
            await self.channel.send(f"🏁 {player.mention} has won UNO!")
            for uid in list(self.hands.keys()):
                uid_int = int(uid)
                remove_users_from_game([uid_int])
                active_fighters.pop(uid_int, None)
            self.started = False
            if self.lobby_id in active_uno_games:
                active_uno_games.pop(self.lobby_id, None)
            return True

        # turn timer begins for next player
        self.last_action_time = asyncio.get_event_loop().time()
        self.notified = False
        return True

    async def call_uno(self, caller, target):
        uid = str(target.id)
        if uid not in self.hands:
            await caller.send("Target not in UNO game.")
            return
        if len(self.hands[uid]) != 1:
            await caller.send("Target is not at UNO.")
            return
        if target.id in self.uno_called:
            await caller.send("Target already called UNO.")
            return
        self.draw(target.id, 2)
        await self.channel.send(f"🎯 {caller.mention} caught {target.mention} without UNO! {target.mention} draws 2 cards.")

    def hand_str(self, user_id):
        hand = self.hands.get(str(user_id), [])
        return "\n".join([f"{idx}: {card}" for idx, card in enumerate(hand)])

    COLOR_EMOJIS = {'Red': '🟥', 'Green': '🟩', 'Blue': '🟦', 'Yellow': '🟨'}
    ACTION_EMOJIS = {'Skip': '⛔', 'Reverse': '🔁', 'Draw2': '➕2'}

    def card_to_display(self, card):
        if card in UnoGame.WILD_CARDS:
            return card
        parts = card.split(' ', 1)
        if len(parts) == 2:
            color, value = parts
            prefix = UnoGame.COLOR_EMOJIS.get(color, '')
            if value.isdigit():
                num_emoji = {
                    '0': '0️⃣', '1': '1️⃣', '2': '2️⃣', '3': '3️⃣', '4': '4️⃣',
                    '5': '5️⃣', '6': '6️⃣', '7': '7️⃣', '8': '8️⃣', '9': '9️⃣'
                }.get(value, value)
                return f"{prefix}{num_emoji}"
            action = UnoGame.ACTION_EMOJIS.get(value, value)
            return f"{prefix}{action}"
        return card

    def hand_embed(self, player_id):
        cards = self.hands.get(str(player_id), [])
        if not cards:
            desc = "Empty hand"
        else:
            desc = '\n'.join([f"{idx}: {self.card_to_display(card)} ({card})" for idx, card in enumerate(cards)])
        emb = discord.Embed(title=f"Your UNO Hand - {len(cards)} cards", description=desc, color=discord.Color.blurple())
        emb.set_footer(text="This message is private and can be dismissed with the button.")
        return emb

    def status_embed(self):
        current = self.current_player()
        embedded_players = "\n".join([
            f"{p.name} ({len(self.hands.get(str(p.id), []))} cards){' (UNO++)' if p.id in self.uno_called else ''}"
            for p in self.players
        ])
        emb = discord.Embed(title=f"UNO Game '{self.lobby_id}'", color=discord.Color.purple())
        emb.add_field(name="Top Card", value=self.card_to_display(self.discard[-1]) + ' ' + self.discard[-1], inline=False)
        emb.add_field(name="Players", value=embedded_players, inline=False)
        emb.add_field(name="Current", value=current and current.name, inline=True)
        emb.add_field(name="Direction", value="Clockwise" if self.direction == 1 else "Counterclockwise", inline=True)
        return emb


class MafiaGame(BaseGame):
    def __init__(self, guild_id, channel, host, lobby_id):
        super().__init__(guild_id, channel, host)
        self.lobby_id = lobby_id
        self.players = []
        self.participants = set()
        self.alive = set()
        self.mafia_id = None
        self.phase = 'lobby'
        self.votes = {}
        self.voted = set()
        self.status_message = None
        self.vote_task = None
        self.current_view = None
        self.kill_view = None

    def add_player(self, player):
        if player in self.players:
            return False
        self.players.append(player)
        self.participants.add(player.id)
        return True

    def remove_player(self, player):
        if player in self.players:
            self.players.remove(player)
            self.alive.discard(player.id)
            player_game.pop(player.id, None)
            return True
        return False

    def get_member_by_id(self, user_id):
        for p in self.players:
            if p.id == user_id:
                return p
        return None

    def start(self):
        if self.phase != 'lobby' or len(self.players) < 3:
            return False
        self.alive = {p.id for p in self.players}
        self.mafia_id = random.choice(list(self.alive))
        self.phase = 'night'
        self.votes = {}
        self.voted = set()
        return True

    def status_embed(self):
        alive_names = ', '.join([self.get_member_by_id(uid).name for uid in self.alive if self.get_member_by_id(uid)])
        mafia_hint = 'Hidden (Mafia has secret kill option)' if self.phase in ['night', 'voting'] else 'N/A'
        emb = discord.Embed(title=f"Mafia Game '{self.lobby_id}'", color=discord.Color.dark_blue())
        emb.add_field(name='Host', value=self.host.name, inline=True)
        emb.add_field(name='Phase', value=self.phase.capitalize(), inline=True)
        emb.add_field(name='Alive', value=alive_names or 'None', inline=False)
        emb.add_field(name='Mafia', value=mafia_hint, inline=False)
        if self.phase == 'voting':
            emb.add_field(name='VotesCast', value=f"{len(self.voted)}/{len(self.alive)} (status only)", inline=False)
        return emb

    async def send_mafia_menu(self):
        mafia = self.get_member_by_id(self.mafia_id)
        if not mafia or mafia.id not in self.alive:
            return
        view = MafiaKillView(self)
        self.kill_view = view
        try:
            await mafia.send('🎭 You are mafia. Choose your target to kill:', view=view)
        except Exception:
            pass

    async def send_vote_menu(self):
        # Reset each voting cycle to prevent stale votes from prior rounds
        self.votes = {}
        self.voted = set()

        # Auto-resolve if the player count has already dropped to Mafia win condition
        if len(self.alive) <= 2:
            await self.channel.send('🔚 Only 2 players remain. Mafia wins.')
            await self.end_game(mafia_won=True)
            return

        self.phase = 'voting'
        vote_view = MafiaVoteView(self)
        self.current_view = vote_view

        if self.vote_task:
            self.vote_task.cancel()
            self.vote_task = None
        self.vote_task = asyncio.create_task(mafia_vote_timer(self))

        if self.status_message:
            try:
                await self.status_message.edit(embed=self.status_embed(), view=vote_view)
            except Exception:
                pass
        else:
            try:
                self.status_message = await self.channel.send(embed=self.status_embed(), view=vote_view)
            except Exception:
                pass
        await self.channel.send('🗳️ Voting begins now! All alive players can vote with buttons. 90s.')

    async def kill_target(self, target_id):
        if self.phase != 'night':
            return False
        if target_id not in self.alive or target_id == self.mafia_id:
            return False
        self.alive.remove(target_id)
        victim = self.get_member_by_id(target_id)
        if victim:
            await self.channel.send(f'☠️ {victim.mention} was killed overnight.')

        # Check immediate win condition after the kill
        if len(self.alive) <= 2:
            await self.channel.send('🔚 Only 2 players remain. Mafia wins.')
            await self.end_game(mafia_won=True)
            return True

        self.votes = {}
        self.voted = set()
        await self.send_vote_menu()
        return True

    async def finalize_vote(self):
        if self.phase != 'voting':
            return

        # Keep the ballots until evaluation is complete
        self.phase = 'night'
        if self.vote_task:
            self.vote_task.cancel()
            self.vote_task = None

        if not self.votes:
            await self.channel.send('😶 No votes cast. Night continues.')
            self.votes = {}
            self.voted = set()
            await self.send_mafia_menu()
            return

        vote_tally = {}
        for voter_id, target_id in self.votes.items():
            if voter_id not in self.alive or target_id not in self.alive:
                continue
            vote_tally[target_id] = vote_tally.get(target_id, 0) + 1

        if not vote_tally:
            await self.channel.send('😶 No valid votes. Night continues.')
            await self.send_mafia_menu()
            return

        max_votes = max(vote_tally.values())
        candidates = [uid for uid, v in vote_tally.items() if v == max_votes]
        selected = random.choice(candidates)
        suspect = self.get_member_by_id(selected)

        if selected == self.mafia_id:
            await self.channel.send(f'🎉 Mafia was caught: {suspect.mention}! Town wins!')
            await self.end_game(mafia_won=False)
            return

        self.alive.remove(selected)
        await self.channel.send(f'❌ Town voted out {suspect.mention}, but it was not mafia. Game continues.')

        if self.mafia_id not in self.alive:
            await self.channel.send('🟢 Mafia has been eliminated. Town wins!')
            await self.end_game(mafia_won=False)
            return

        if len(self.alive) <= 2:
            await self.channel.send('🔚 Too few town members left. Mafia wins.')
            await self.end_game(mafia_won=True)
            return

        await self.channel.send('🌙 Night falls again. Mafia chooses a target.')
        await self.send_mafia_menu()

    async def end_game(self, mafia_won: bool | None = None):
        self.phase = 'ended'

        if mafia_won is not None:
            await update_stats_mafia(self, mafia_won)

        # Clean up every participant to avoid stale “in a game” user lock.
        for user_id in self.participants:
            player_game.pop(user_id, None)
            active_fighters.pop(user_id, None)

        if self.vote_task:
            self.vote_task.cancel()
            self.vote_task = None

        self.players.clear()
        self.participants.clear()
        self.alive.clear()

        active_mafia_games.pop(self.lobby_id, None)
        if self.status_message:
            try:
                await self.status_message.edit(content='⚠️ Mafia game ended.', embed=None, view=None)
            except Exception:
                pass


class MafiaKillView(discord.ui.View):
    def __init__(self, game: MafiaGame):
        super().__init__(timeout=90)
        self.game = game
        for uid in list(game.alive):
            if uid == game.mafia_id:
                continue
            member = game.get_member_by_id(uid)
            if not member:
                continue
            btn = discord.ui.Button(label=member.name, style=discord.ButtonStyle.danger)
            async def btn_callback(interaction: discord.Interaction, target_id=uid, target_name=member.name):
                if interaction.user.id != self.game.mafia_id:
                    return await interaction.response.send_message('Only mafia can choose kills.', ephemeral=True)
                valid = await self.game.kill_target(target_id)
                if not valid:
                    return await interaction.response.send_message('Invalid kill target.', ephemeral=True)
                self.stop()
                return await interaction.response.send_message(f'You targeted {target_name}.', ephemeral=True)
            btn.callback = btn_callback
            self.add_item(btn)

    async def on_timeout(self):
        if self.game.phase == 'night':
            await self.game.channel.send('⏰ Mafia did not act. Voting proceeds with no kill.')
            self.game.votes = {}
            await self.game.send_vote_menu()


class MafiaVoteView(discord.ui.View):
    def __init__(self, game: MafiaGame):
        super().__init__(timeout=90)
        self.game = game
        for uid in sorted(game.alive):
            member = game.get_member_by_id(uid)
            if not member:
                continue
            btn = discord.ui.Button(label=member.name, style=discord.ButtonStyle.primary, custom_id=f"mafia_vote_{uid}")

            async def vote_callback(interaction: discord.Interaction, target_id=uid, target_name=member.name):
                if self.game.phase != 'voting':
                    return await interaction.response.send_message('Voting is not active.', ephemeral=True)
                if interaction.user.id not in self.game.alive:
                    return await interaction.response.send_message('Only alive players can vote.', ephemeral=True)

                already_voted = interaction.user.id in self.game.voted
                self.game.votes[interaction.user.id] = target_id
                self.game.voted.add(interaction.user.id)

                # update live voting status (secret target)
                if self.game.status_message:
                    try:
                        await self.game.status_message.edit(embed=self.game.status_embed(), view=self)
                    except Exception:
                        pass

                await interaction.response.send_message(
                    f'Vote registered{ " (changed)" if already_voted else ""}.', ephemeral=True
                )

                if len(self.game.voted) >= len(self.game.alive):
                    if self.game.vote_task:
                        self.game.vote_task.cancel()
                        self.game.vote_task = None
                    await self.game.channel.send('🕒 All alive players have voted; tallying now...')
                    self.stop()
                    await self.game.finalize_vote()

            btn.callback = vote_callback
            self.add_item(btn)

    async def on_timeout(self):
        if self.game.phase == 'voting':
            await self.game.channel.send('⏰ Voting time is over.')
            await self.game.finalize_vote()


async def mafia_vote_timer(game: MafiaGame):
    await asyncio.sleep(90)
    await game.channel.send('⏰ Voting time is over.')
    await game.finalize_vote()


class WildColorView(discord.ui.View):
    def __init__(self, game: UnoGame, player: discord.Member, card_index: int):
        super().__init__(timeout=60)
        self.game = game
        self.player = player
        self.card_index = card_index

    async def on_timeout(self):
        self.stop()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.player.id:
            await interaction.response.send_message("This is not your color selector.", ephemeral=True)
            return False
        return True

    async def try_play_wild(self, interaction: discord.Interaction, color: str):
        success = await self.game.play_card(self.player, self.card_index, chosen_color=color)
        if success:
            for p in self.game.players:
                await self.game.send_hand_dm(p)
            if self.game.status_message:
                await self.game.status_message.edit(embed=self.game.status_embed(), view=UnoControlView(self.game))
            return await interaction.response.send_message(f"Color set to {color}, card played.", ephemeral=True)
        return await interaction.response.send_message("Failed to play wild card with that color.", ephemeral=True)

    @discord.ui.button(label="Red", style=discord.ButtonStyle.danger)
    async def choose_red(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.try_play_wild(interaction, 'Red')

    @discord.ui.button(label="Green", style=discord.ButtonStyle.success)
    async def choose_green(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.try_play_wild(interaction, 'Green')

    @discord.ui.button(label="Blue", style=discord.ButtonStyle.primary)
    async def choose_blue(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.try_play_wild(interaction, 'Blue')

    @discord.ui.button(label="Yellow", style=discord.ButtonStyle.secondary)
    async def choose_yellow(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.try_play_wild(interaction, 'Yellow')


class UnoHandView(discord.ui.View):
    def __init__(self, game: UnoGame, player: discord.Member):
        super().__init__(timeout=120)
        self.game = game
        self.player = player
        self.selected = set()

        cards = self.game.hands.get(str(player.id), [])
        for idx, card in enumerate(cards[:20]):
            label = self.game.card_to_display(card)
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=f"uno_card_{idx}")
            async def card_callback(interaction: discord.Interaction, idx=idx, btn=btn):
                if interaction.user.id != self.player.id:
                    return await interaction.response.send_message("Not your hand.", ephemeral=True)
                if idx in self.selected:
                    self.selected.remove(idx)
                    btn.style = discord.ButtonStyle.secondary
                    await interaction.response.edit_message(content=f"Deselected {label}.", view=self)
                else:
                    self.selected.add(idx)
                    btn.style = discord.ButtonStyle.success
                    await interaction.response.edit_message(content=f"Selected {label}.", view=self)
            btn.callback = card_callback
            self.add_item(btn)

        self.add_item(discord.ui.Button(label="Play Selected", style=discord.ButtonStyle.success, custom_id="uno_play_selected"))
        self.add_item(discord.ui.Button(label="Dismiss", style=discord.ButtonStyle.danger, custom_id="uno_dismiss"))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.player.id

    async def on_timeout(self):
        self.stop()

    async def on_item_interaction(self, interaction: discord.Interaction):
        cid = interaction.data.get('custom_id')
        if cid == 'uno_play_selected':
            if not self.selected:
                return await interaction.response.send_message("No card selected.", ephemeral=True)
            if interaction.user.id != self.game.current_player().id:
                return await interaction.response.send_message("Not your turn.", ephemeral=True)
            cards = self.game.hands.get(str(interaction.user.id), [])
            selected_wild = [idx for idx in sorted(self.selected, reverse=True) if idx < len(cards) and cards[idx] in UnoGame.WILD_CARDS]
            if selected_wild:
                # only handle one wild at a time for color selection
                card_index = selected_wild[0]
                view = WildColorView(self.game, interaction.user, card_index)
                return await interaction.response.send_message("Choose a color for your wild card:", view=view, ephemeral=True)

            for idx in sorted(self.selected, reverse=True):
                cards = self.game.hands.get(str(interaction.user.id), [])
                if idx >= len(cards):
                    continue
                card = cards[idx]
                valid = await self.game.play_card(interaction.user, idx)
                if not valid:
                    return await interaction.response.send_message(f"Cannot play {card}.", ephemeral=True)
            self.selected.clear()
            if self.game.status_message:
                await self.game.status_message.edit(embed=self.game.status_embed(), view=UnoControlView(self.game))
            for p in self.game.players:
                await self.game.send_hand_dm(p)
            return await interaction.response.send_message("Played selected card(s).", ephemeral=True)

        if cid == 'uno_dismiss':
            self.stop()
            return await interaction.response.edit_message(content="Hand view closed.", embed=None, view=None)

        return await interaction.response.defer(ephemeral=True)


class UnoControlView(discord.ui.View):
    def __init__(self, game: UnoGame):
        super().__init__(timeout=None)
        self.game = game

    async def update_status(self, interaction):
        if self.game.status_message:
            await self.game.status_message.edit(embed=self.game.status_embed(), view=self)

    @discord.ui.button(label="Draw Card", style=discord.ButtonStyle.primary)
    async def draw_card(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.game.current_player().id:
            return await interaction.response.send_message("Not your turn.", ephemeral=True)
        drawn = self.game.draw(interaction.user.id, 1)
        await interaction.response.send_message(f"You drew: {', '.join([self.game.card_to_display(c) for c in drawn])}", ephemeral=True)
        self.game.advance_turn(1)
        if self.game.status_message:
            await self.game.status_message.edit(embed=self.game.status_embed(), view=self)

    @discord.ui.button(label="Show Hand", style=discord.ButtonStyle.secondary)
    async def show_hand(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in [p.id for p in self.game.players]:
            return await interaction.response.send_message("You are not in this game.", ephemeral=True)
        hand_embed = self.game.hand_embed(interaction.user.id)
        return await interaction.response.send_message(embed=hand_embed, view=UnoHandView(self.game, interaction.user), ephemeral=True)

    @discord.ui.button(label="Call UNO", style=discord.ButtonStyle.secondary)
    async def call_uno(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in self.game.hands or len(self.game.hands[str(interaction.user.id)]) != 1:
            return await interaction.response.send_message("You can only call UNO when you have one card.", ephemeral=True)
        self.game.uno_called.add(interaction.user.id)
        if self.game.status_message:
            await self.game.status_message.edit(embed=self.game.status_embed(), view=self)
        return await interaction.response.send_message("UNO called!", ephemeral=True)


def format_duel_snapshot(view: 'DuelView'):
    return (f"Duel snapshot:\n"
            f"- {view.p1.name}: {view.hp[view.p1.id]} HP\n"
            f"- {view.p2.name}: {view.hp[view.p2.id]} HP\n"
            f"- Turn: {view.turn.name}\n"
            f"- Last action: {view.last_status}\n")


def user_can_join_game(user_id):
    return player_game.get(user_id) is None


def assign_users_to_game(user_ids, game_type):
    for uid in user_ids:
        player_game[uid] = game_type


def remove_users_from_game(user_ids):
    for uid in user_ids:
        if uid in player_game:
            del player_game[uid]


def normalize_lobby_id(lobby_id: str):
    lid = str(lobby_id).strip()
    if not lid:
        return None
    if len(lid) > 6:
        lid = lid[:6]
    return lid


def create_rr_lobby_id(guild_id, preferred=None):
    lobby_map = rr_lobbies.setdefault(guild_id, {})
    if preferred:
        lid = normalize_lobby_id(preferred)
        if not lid:
            return None
        if lid not in lobby_map:
            return lid
        suffix = 2
        while True:
            cand = f"{lid[:6-(len(str(suffix))+1)]}#{suffix}" if len(lid)+len(str(suffix))+1 > 6 else f"{lid}#{suffix}"
            if cand not in lobby_map and len(cand) <= 6:
                return cand
            suffix += 1
            if suffix > 99:
                break
        return None

    base = 1
    while base <= 999999:
        lid = str(base)
        if lid not in lobby_map:
            return lid
        base += 1
    return None



def determine_auto_winner(view: 'DuelView', canceller: discord.Member):
    p1_hp = view.hp[view.p1.id]
    p2_hp = view.hp[view.p2.id]
    opponent = view.p2 if canceller.id == view.p1.id else view.p1

    # Delaying player loses if they are on turn and >30s inactivity
    if view.turn.id == canceller.id and (asyncio.get_event_loop().time() - view.last_action_time) > 30:
        return opponent, canceller, "Timeout delay penalty"

    # If canceller was very low (losing) then winner goes to opponent.
    if (canceller.id == view.p1.id and p1_hp <= 25 and p1_hp < p2_hp) or (canceller.id == view.p2.id and p2_hp <= 25 and p2_hp < p1_hp):
        return opponent, canceller, "Low HP disadvantage"

    # Otherwise, choose the player with more HP as winner (a fair fallback)
    if p1_hp > p2_hp:
        return view.p1, view.p2, "Higher HP advantage"
    if p2_hp > p1_hp:
        return view.p2, view.p1, "Higher HP advantage"

    # Ties default to canceller losing
    return opponent, canceller, "Tied HP, canceller loses"


async def normalize_stats_player(player):
    pid = str(player.id)
    is_new = pid not in stats
    if is_new:
        stats[pid] = {
            "wins": 0,
            "streak": 0,
            "highest_streak": 0,
            "name": player.name,
            "xp": 0,
            "level": 1,
            "wins_duel": 0,
            "wins_rps": 0,
            "wins_rr": 0,
            "wins_mafia": 0,
            "wins_town": 0,
            "losses_mafia": 0,
            "losses_town": 0,
            "games_duel": 0,
            "games_rps": 0,
            "games_rr": 0,
            "games_mafia": 0,
            "opt_out_dms": False,
        }
        # Send DM
        try:
            embed = discord.Embed(title="Welcome to Fight Club Bot!", description="Do you want to receive DMs about news and updates?", color=0x00ff00)
            view = DMOptView(player)
            await player.send(embed=embed, view=view)
        except:
            pass  # If can't DM, ignore
    else:
        stats[pid]["name"] = player.name
        # Migrate old field
        if "no_updates" in stats[pid]:
            stats[pid]["opt_out_dms"] = stats[pid]["no_updates"]
            del stats[pid]["no_updates"]
        for field in ["highest_streak", "wins_duel", "wins_rps", "wins_rr", "wins_mafia", "wins_town", "losses_mafia", "losses_town", "games_duel", "games_rps", "games_rr", "games_mafia", "streak", "opt_out_dms"]:
            if field not in stats[pid]:
                stats[pid][field] = 0 if field != "opt_out_dms" else False
    return is_new


async def update_stats(winner, loser, mode=GAME_DUEL):
    await normalize_stats_player(winner)
    await normalize_stats_player(loser)

    w_id = str(winner.id)
    l_id = str(loser.id)

    stats[w_id]["wins"] += 1
    stats[w_id]["streak"] += 1
    stats[w_id][f"wins_{mode}"] += 1
    stats[w_id][f"games_{mode}"] += 1
    stats[l_id][f"games_{mode}"] += 1
    stats[l_id]["streak"] = 0

    if stats[w_id]["streak"] > stats[w_id]["highest_streak"]:
        stats[w_id]["highest_streak"] = stats[w_id]["streak"]

    stats[w_id]["xp"] += 50
    if stats[w_id]["xp"] >= (stats[w_id]["level"] * 100):
        stats[w_id]["level"] += 1
        stats[w_id]["xp"] = 0

    stats[l_id]["streak"] = 0
    save_stats()


async def update_stats_rr(winner, losers):
    await normalize_stats_player(winner)
    for loser in losers:
        await normalize_stats_player(loser)

    w_id = str(winner.id)
    stats[w_id]["wins"] += 1
    stats[w_id]["streak"] += 1
    stats[w_id]["wins_rr"] += 1
    stats[w_id]["games_rr"] += 1
    if stats[w_id]["streak"] > stats[w_id]["highest_streak"]:
        stats[w_id]["highest_streak"] = stats[w_id]["streak"]
    stats[w_id]["xp"] += 50
    if stats[w_id]["xp"] >= (stats[w_id]["level"] * 100):
        stats[w_id]["level"] += 1
        stats[w_id]["xp"] = 0

    for loser in losers:
        l_id = str(loser.id)
        stats[l_id]["games_rr"] += 1
        stats[l_id]["streak"] = 0
    save_stats()


async def update_stats_mafia(game, mafia_won):
    for player in game.players:
        await normalize_stats_player(player)
        pid = str(player.id)
        stats[pid]["games_mafia"] += 1

        is_mafia = player.id == game.mafia_id
        if mafia_won:
            if is_mafia:
                stats[pid]["wins_mafia"] += 1
                stats[pid]["wins"] += 1
                stats[pid]["streak"] += 1
            else:
                stats[pid]["losses_town"] += 1
                stats[pid]["streak"] = 0
        else:
            if is_mafia:
                stats[pid]["losses_mafia"] += 1
                stats[pid]["streak"] = 0
            else:
                stats[pid]["wins_town"] += 1
                stats[pid]["wins"] += 1
                stats[pid]["streak"] += 1

        if stats[pid]["streak"] > stats[pid].get("highest_streak", 0):
            stats[pid]["highest_streak"] = stats[pid]["streak"]

    save_stats()

# --- Views ---

class ChallengeView(discord.ui.View):
    def __init__(self, challenger, opponent):
        super().__init__(timeout=60.0)
        self.challenger = challenger
        self.opponent = opponent
        self.accepted = None

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.green)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.opponent.id:
            return await interaction.response.send_message("This isn't your challenge!", ephemeral=True)
        self.accepted = True
        self.stop()

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.red)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.opponent.id:
            return await interaction.response.send_message("Only the opponent can decline.", ephemeral=True)
        self.accepted = False
        self.stop()

class DMOptView(discord.ui.View):
    def __init__(self, user):
        super().__init__(timeout=None)
        self.user = user

    @discord.ui.button(label="Opt-in to DMs", style=discord.ButtonStyle.green)
    async def opt_in(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("This is not for you!", ephemeral=True)
        await normalize_stats_player(interaction.user)
        stats[str(interaction.user.id)]["opt_out_dms"] = False
        save_stats()
        await interaction.response.send_message("✅ You have opted in to receive DMs about news and updates.", ephemeral=True)

    @discord.ui.button(label="Opt-out of DMs", style=discord.ButtonStyle.red)
    async def opt_out(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("This is not for you!", ephemeral=True)
        await normalize_stats_player(interaction.user)
        stats[str(interaction.user.id)]["opt_out_dms"] = True
        save_stats()
        await interaction.response.send_message("✅ You have opted out of DMs about news and updates.", ephemeral=True)

class DMOptOutView(discord.ui.View):
    def __init__(self, user):
        super().__init__(timeout=None)
        self.user = user

    @discord.ui.button(label="Opt-out of DMs", style=discord.ButtonStyle.red)
    async def opt_out(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user.id:
            return await interaction.response.send_message("This is not for you!", ephemeral=True)
        await normalize_stats_player(interaction.user)
        stats[str(interaction.user.id)]["opt_out_dms"] = True
        save_stats()
        await interaction.response.send_message("✅ You have opted out of DMs about news and updates.", ephemeral=True)

class DuelView(discord.ui.View):
    def __init__(self, p1, p2, message=None):
        super().__init__(timeout=300)
        self.p1, self.p2 = p1, p2
        self.message = message
        self.hp = {p1.id: 100, p2.id: 100}
        self.turn = p1
        self.uppercut_spent = {p1.id: False, p2.id: False}
        self.awaiting_finish = False
        self.last_action_time = asyncio.get_event_loop().time()
        self.last_status = "Duel started."

    def get_embed(self, action_log="The duel begins!"):
        embed = discord.Embed(title="⚔️ PVP Duel", color=discord.Color.red())
        
        def status(p):
            p_data = stats.get(str(p.id), {"level": 1})
            txt = f"Lvl {p_data['level']} | HP: **{self.hp[p.id]}**"
            if self.hp[p.id] <= 25: txt += " 💢 **RAGE**"
            return txt

        embed.add_field(name=self.p1.name, value=status(self.p1), inline=True)
        embed.add_field(name=self.p2.name, value=status(self.p2), inline=True)
        
        turn_text = f"🚨 {self.turn.name} FINISHER!" if self.awaiting_finish else f"Turn: {self.turn.name}"
        embed.description = f"{action_log}\n\n**{turn_text}**"
        return embed

    def update_buttons(self):
        self.clear_items()
        defender_id = self.p2.id if self.turn == self.p1 else self.p1.id
        
        if 0 < self.hp[defender_id] <= 15:
            self.awaiting_finish = True
            btn = discord.ui.Button(label="🔥 FINISHING SHOT", style=discord.ButtonStyle.secondary)
            btn.callback = self.finisher_callback
            self.add_item(btn)
            return

        self.awaiting_finish = False
        self.add_item(self.punch_btn)
        self.add_item(self.kick_btn)
        if not self.uppercut_spent[self.turn.id]:
            self.add_item(self.uppercut_btn)

    async def finisher_callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.turn.id: return
        attacker, defender = self.turn, (self.p2 if self.turn == self.p1 else self.p1)
        self.last_action_time = asyncio.get_event_loop().time()
        if random.choice(["heads", "tails"]) == "heads":
            self.last_status = f"🪙 Heads! {attacker.name} hit the Finisher!"
            await self.end_game(interaction, attacker, defender, self.last_status)
        else:
            self.turn = defender
            self.last_status = "❌ Finisher missed!"
            self.update_buttons()
            await interaction.response.edit_message(embed=self.get_embed(self.last_status), view=self)

    async def handle_attack(self, interaction, style):
        if interaction.user.id != self.turn.id: return
        attacker, defender = self.turn, (self.p2 if self.turn == self.p1 else self.p1)
        dmg, fail, backfire = 0, 0, False

        if style == "Punch":
            fail, dmg = 10, random.randint(1, 20)
            if dmg == 1: backfire = True
        elif style == "Kick":
            fail, dmg = 20, random.randint(5, 15)
            if dmg == 5: backfire = True
        elif style == "Uppercut":
            fail, dmg = 40, random.randint(16, 26)
            self.uppercut_spent[attacker.id] = True

        if not backfire and dmg > 0 and self.hp[attacker.id] <= 25: dmg += 5
        
        if backfire:
            self.hp[attacker.id] -= 5
            log = f"🥴 {attacker.name} tripped! -5 HP backfire."
        elif random.randint(1, 100) <= fail:
            log = f"🛡️ {attacker.name} missed the {style}!"
        else:
            self.hp[defender.id] -= dmg
            log = f"💥 {attacker.name} landed {style} for {dmg} damage!"

        self.last_action_time = asyncio.get_event_loop().time()
        self.last_status = log

        if self.hp[defender.id] <= 0:
            await self.end_game(interaction, attacker, defender, log)
        elif self.hp[attacker.id] <= 0:
            await self.end_game(interaction, defender, attacker, f"{log}\n{attacker.name} knocked themselves out!")
        else:
            if self.hp[defender.id] > 15:
                self.turn = defender
            self.update_buttons()
            await interaction.response.edit_message(embed=self.get_embed(log), view=self)

    async def end_game(self, interaction, winner, loser, log):
        active_games.pop(self.message.id, None)
        await update_stats(winner, loser, GAME_DUEL)
        active_fighters.pop(winner.id, None)
        active_fighters.pop(loser.id, None)
        remove_users_from_game([winner.id, loser.id])
        await interaction.response.edit_message(content=f"{log}\n🏆 **{winner.name} WINS! (+50 XP)**", embed=self.get_embed(), view=None)
        self.stop()

    @discord.ui.button(label="Punch", style=discord.ButtonStyle.primary)
    async def punch_btn(self, interaction, btn): await self.handle_attack(interaction, "Punch")
    @discord.ui.button(label="Kick", style=discord.ButtonStyle.success)
    async def kick_btn(self, interaction, btn): await self.handle_attack(interaction, "Kick")
    @discord.ui.button(label="Uppercut", style=discord.ButtonStyle.danger)
    async def uppercut_btn(self, interaction, btn): await self.handle_attack(interaction, "Uppercut")


class RPSView(discord.ui.View):
    def __init__(self, p1, p2, message=None):
        super().__init__(timeout=120)
        self.p1 = p1
        self.p2 = p2
        self.message = message
        self.choices = {}

    def get_embed(self, text="Rock-Paper-Scissors"):
        # Hide individual choices until both have selected;
        # show [CHOSEN] for players who already picked
        c1 = self.choices.get(self.p1.id)
        c2 = self.choices.get(self.p2.id)

        def label(p, c):
            if c is None:
                return "..."
            if c1 is not None and c2 is not None:
                return c
            return "[CHOSEN]"

        p1_status = label(self.p1, c1)
        p2_status = label(self.p2, c2)

        status = f"{self.p1.name}: {p1_status} | {self.p2.name}: {p2_status}"

        if c1 is not None and c2 is not None:
            # both selected and visible
            status = f"{self.p1.name}: {c1} | {self.p2.name}: {c2}"

        embed = discord.Embed(title="✊ Rock Paper Scissors", description=f"{text}\n{status}", color=discord.Color.purple())
        return embed

    async def resolve(self):
        c1 = self.choices.get(self.p1.id)
        c2 = self.choices.get(self.p2.id)
        result = None
        if c1 == c2:
            result = "draw"
        elif (c1 == 'rock' and c2 == 'scissors') or (c1 == 'paper' and c2 == 'rock') or (c1 == 'scissors' and c2 == 'paper'):
            result = 'p1'
        else:
            result = 'p2'

        if result == 'draw':
            active_games.pop(self.message.id, None)
            if self.p1.id in active_fighters:
                active_fighters.pop(self.p1.id, None)
            if self.p2.id in active_fighters:
                active_fighters.pop(self.p2.id, None)
            remove_users_from_game([self.p1.id, self.p2.id])
            await self.message.edit(embed=self.get_embed("It is a draw! Rematch by reusing /rps command."), view=None)
            return

        winner = self.p1 if result == 'p1' else self.p2
        loser = self.p2 if result == 'p1' else self.p1
        active_games.pop(self.message.id, None)
        if winner.id in active_fighters:
            active_fighters.pop(winner.id, None)
        if loser.id in active_fighters:
            active_fighters.pop(loser.id, None)
        await update_stats(winner, loser, GAME_RPS)
        remove_users_from_game([self.p1.id, self.p2.id])

        await self.message.edit(embed=discord.Embed(title="🎉 RPS Result", description=f"{winner.name} wins! ({c1} vs {c2})", color=discord.Color.gold()), view=None)

    async def choose(self, interaction, choice):
        if interaction.user.id not in (self.p1.id, self.p2.id):
            return await interaction.response.send_message("You are not in this RPS match.", ephemeral=True)
        if interaction.user.id in self.choices:
            return await interaction.response.send_message("You already chose.", ephemeral=True)

        self.choices[interaction.user.id] = choice
        await interaction.response.send_message(f"You chose {choice}.", ephemeral=True)

        await self.message.edit(embed=self.get_embed())

        if len(self.choices) == 2:
            await self.resolve()

    @discord.ui.button(label="Rock", style=discord.ButtonStyle.primary)
    async def rock_btn(self, interaction, button):
        await self.choose(interaction, 'rock')

    @discord.ui.button(label="Paper", style=discord.ButtonStyle.success)
    async def paper_btn(self, interaction, button):
        await self.choose(interaction, 'paper')

    @discord.ui.button(label="Scissors", style=discord.ButtonStyle.danger)
    async def scissors_btn(self, interaction, button):
        await self.choose(interaction, 'scissors')


class RRView(discord.ui.View):
    def __init__(self, players, message=None):
        super().__init__(timeout=300)
        self.players = list(players)
        self.message = message
        self.current = 0
        self.last_action_time = asyncio.get_event_loop().time()
        self.notified = False
        self.chamber = None
        self.running = True
        self.eliminated = []
        self.auto_task = asyncio.create_task(self.auto_watch())

    def get_status(self):
        alive = ', '.join([p.name for p in self.players])
        return f"Current: {self.players[self.current].name}\nAlive: {alive}"

    def get_embed(self, text="Russian Roulette"):
        embed = discord.Embed(title="🔫 Russian Roulette", description=f"{text}\n{self.get_status()}", color=discord.Color.dark_red())
        return embed

    async def end_game(self, winner):
        active_games.pop(self.message.id, None)
        losers = [p for p in self.eliminated if p.id != winner.id]
        # Include any not-eliminated players except winner if they are still in players list
        losers += [p for p in self.players if p.id != winner.id]

        await update_stats_rr(winner, losers)
        remove_users_from_game([p.id for p in self.players] + [p.id for p in self.eliminated])
        for p in self.players + self.eliminated:
            active_fighters.pop(p.id, None)
        self.running = False
        if self.auto_task and not self.auto_task.done():
            self.auto_task.cancel()
        await self.message.edit(embed=discord.Embed(title="🏆 RR Winner", description=f"{winner.name} survives and wins!", color=discord.Color.gold()), view=None)
        self.stop()

    def _use_chamber(self):
        if self.chamber is not None:
            chamber = self.chamber
            self.chamber = None
        else:
            chamber = random.randint(1, 6)
        return chamber

    async def process_shot(self, actor, chamber):
        if chamber == 1:
            dead = self.players.pop(self.current)
            self.eliminated.append(dead)
            active_fighters.pop(dead.id, None)
            remove_users_from_game([dead.id])

            if len(self.players) == 1:
                await self.message.channel.send(f"💥 {dead.name} is dead. {self.players[0].name} wins!")
                await self.end_game(self.players[0])
                return
            else:
                if self.current >= len(self.players):
                    self.current = 0
                await self.message.channel.send(f"💥 {dead.name} is dead.")
                await self.message.edit(embed=self.get_embed(f"{dead.name} died. Next turn."))
                self.last_action_time = asyncio.get_event_loop().time()
                self.notified = False
                return
        else:
            self.current = (self.current + 1) % len(self.players)
            await self.message.channel.send("🟢 Click! You're alive.")
            await self.message.edit(embed=self.get_embed(f"{actor.name} is safe. Next turn."))
            self.last_action_time = asyncio.get_event_loop().time()
            self.notified = False

    @discord.ui.button(label="Pull Trigger", style=discord.ButtonStyle.danger)
    async def pull(self, interaction, button):
        actor = interaction.user
        if actor.id != self.players[self.current].id:
            return await interaction.response.send_message("Not your turn.", ephemeral=True)

        chamber = self._use_chamber()
        await interaction.response.send_message(f"🎯 {actor.name} pulled the trigger (chamber={chamber})", ephemeral=False)
        await self.process_shot(actor, chamber)

    @discord.ui.button(label="Spin Barrel", style=discord.ButtonStyle.secondary)
    async def spin(self, interaction, button):
        actor = interaction.user
        if actor.id != self.players[self.current].id:
            return await interaction.response.send_message("Not your turn.", ephemeral=True)

        self.chamber = random.randint(1, 6)
        self.last_action_time = asyncio.get_event_loop().time()
        self.notified = False
        await interaction.response.send_message(f"🎲 {actor.name} spun the barrel (next shot is set).", ephemeral=False)
        await self.message.edit(embed=self.get_embed(f"{actor.name} spun the barrel."))

    async def auto_watch(self):
        try:
            while self.running and len(self.players) > 1:
                now = asyncio.get_event_loop().time()
                elapsed = now - self.last_action_time
                if elapsed >= 30:
                    actor = self.players[self.current]
                    await self.message.channel.send(f"⏰ {actor.mention} took too long; auto pulling trigger.")
                    chamber = self._use_chamber()
                    await self.process_shot(actor, chamber)
                elif elapsed >= 15 and not self.notified:
                    actor = self.players[self.current]
                    self.notified = True
                    await self.message.channel.send(f"⏰ {actor.mention}, your turn in RR. You have 15s to act.")
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

@bot.command()
async def duel(ctx, opponent: discord.Member):
    if opponent.bot or opponent == ctx.author:
        return await ctx.send("You cannot duel bots or yourself!")

    if ctx.author.id in active_fighters or opponent.id in active_fighters or not user_can_join_game(ctx.author.id) or not user_can_join_game(opponent.id):
        return await ctx.send("❌ One of you is already in a duel or in another game!")

    # Placeholder to reserve the spot
    active_fighters[ctx.author.id] = "PENDING"
    active_fighters[opponent.id] = "PENDING"

    view = ChallengeView(ctx.author, opponent)
    msg = await ctx.send(f"⚔️ {opponent.mention}, {ctx.author.mention} wants to duel! (60s to Respond)", view=view)
    
    await view.wait()
    
    if view.accepted:
        duel_v = DuelView(ctx.author, opponent, message=msg)
        active_fighters[ctx.author.id] = duel_v
        active_fighters[opponent.id] = duel_v
        assign_users_to_game([ctx.author.id, opponent.id], GAME_DUEL)
        duel_v.update_buttons()
        active_games[msg.id] = {'view': duel_v}
        await msg.edit(content=None, embed=duel_v.get_embed(), view=duel_v)
    else:
        active_fighters.pop(ctx.author.id, None)
        active_fighters.pop(opponent.id, None)
        await msg.edit(content="Challenge declined or timed out.", view=None)

@bot.command()
async def rps(ctx, opponent: discord.Member):
    if opponent.bot or opponent == ctx.author:
        return await ctx.send("You cannot play RPS against bots or yourself!")

    if not user_can_join_game(ctx.author.id) or not user_can_join_game(opponent.id):
        return await ctx.send("One of you is already in a game.")

    assign_users_to_game([ctx.author.id, opponent.id], GAME_RPS)
    view = ChallengeView(ctx.author, opponent)
    msg = await ctx.send(f"✊🎏 {opponent.mention}, {ctx.author.mention} challenged you to RPS! (60s)", view=view)
    await view.wait()

    if view.accepted:
        rps_view = RPSView(ctx.author, opponent, message=msg)
        active_fighters[ctx.author.id] = rps_view
        active_fighters[opponent.id] = rps_view
        active_games[msg.id] = {'view': rps_view}
        await msg.edit(content=None, embed=rps_view.get_embed(), view=rps_view)
    else:
        remove_users_from_game([ctx.author.id, opponent.id])
        await msg.edit(content="RPS challenge declined or timed out.", view=None)


@bot.command()
async def rr(ctx, action: str = None, lobby_id: str = None):
    guild = ctx.guild
    if not guild:
        return await ctx.send("Russian Roulette is a server/game command, not DM.")

    # If command is run inside a thread, keep the thread as notification only,
    # and send the actual main game control message into the parent channel.
    target_channel = ctx.channel
    if isinstance(ctx.channel, discord.Thread) and ctx.channel.parent:
        await ctx.send(f"ℹ️ Russian Roulette controls are not usable inside a thread; using parent channel {ctx.channel.parent.mention} for the game menu.")
        target_channel = ctx.channel.parent

    async def reply(msg):
        return await target_channel.send(msg)

    action = (action or "status").lower()
    server_lobbies = rr_lobbies.setdefault(guild.id, {})

    # Determine requested lobby ID vs lobby the user is in (membership)
    normalized_lobby_id = normalize_lobby_id(lobby_id)
    requested_lobby_id = normalized_lobby_id if normalized_lobby_id else None
    member_lobby_id = None
    for lid, lobby in server_lobbies.items():
        if ctx.author in lobby['players']:
            member_lobby_id = lid
            break

    # Block if user is in a non-RR game and attempting RR actions
    if action in ('create', 'join', 'start') and ctx.author.id in player_game and player_game[ctx.author.id] != GAME_RR:
        return await reply(f"🚫 You are already in another game ({player_game[ctx.author.id]}), cannot {action} RR.")

    if action == 'create':
        if member_lobby_id:
            return await reply(f"You are already in lobby '{member_lobby_id}', cannot create another.")
        if not user_can_join_game(ctx.author.id):
            return await reply("You are already in another game.")

        lid = create_rr_lobby_id(guild.id, lobby_id)
        if not lid:
            return await reply("Unable to create a lobby ID (max 6 chars and capacity exceeded).")

        server_lobbies[lid] = {'host': ctx.author.id, 'host_name': ctx.author.name, 'players': [ctx.author], 'message': None}
        assign_users_to_game([ctx.author.id], GAME_RR)
        save_lobbies_state()
        return await reply(f"🔫 RR lobby '{lid}' created by {ctx.author.mention}. Join with `/rr join {lid}`. Start with `/rr start {lid}`.")

    if action == 'join':
        if not requested_lobby_id:
            return await reply("Specify lobby ID: `/rr join <id>`.")
        if member_lobby_id:
            return await reply(f"You are already in lobby '{member_lobby_id}', cannot join another.")
        if not user_can_join_game(ctx.author.id):
            return await reply("You are already in another game.")

        lobby = server_lobbies.get(requested_lobby_id)
        if not lobby:
            return await reply(f"No RR lobby '{requested_lobby_id}' exists.")
        if ctx.author in lobby['players']:
            return await reply("You are already in this RR lobby.")
        if len(lobby['players']) >= 6:
            return await reply("RR lobby is full (max 6 players).")

        lobby['players'].append(ctx.author)
        assign_users_to_game([ctx.author.id], GAME_RR)
        save_lobbies_state()
        return await reply(f"✅ {ctx.author.mention} joined RR lobby '{requested_lobby_id}' ({len(lobby['players'])}/6).")

    if action == 'leave':
        chosen_id = requested_lobby_id or member_lobby_id
        if not chosen_id:
            return await reply("No RR lobby specified and you're not in any lobby. Use `/rr leave <id>`. ")

        lobby = server_lobbies.get(chosen_id)
        if lobby and ctx.author in lobby['players']:
            lobby['players'].remove(ctx.author)
            remove_users_from_game([ctx.author.id])
            if ctx.author.id == lobby['host'] and lobby['players']:
                lobby['host'] = lobby['players'][0].id
                lobby['host_name'] = lobby['players'][0].name
            if len(lobby['players']) < 2:
                remaining = [p.id for p in lobby['players']]
                server_lobbies.pop(chosen_id, None)
                if remaining:
                    remove_users_from_game(remaining)
                save_lobbies_state()
                return await reply(f"{ctx.author.mention} left. RR lobby '{chosen_id}' dissolved (too few players).")
            save_lobbies_state()
            return await reply(f"{ctx.author.mention} left RR lobby '{chosen_id}' ({len(lobby['players'])}/6).")

        # leaving active game mid-match
        if ctx.author.id in player_game and player_game[ctx.author.id] == GAME_RR and ctx.author.id in active_fighters:
            rr_view = active_fighters.get(ctx.author.id)
            if isinstance(rr_view, RRView):
                for p in rr_view.players:
                    if p.id == ctx.author.id:
                        rr_view.players.remove(p)
                        break
                active_fighters.pop(ctx.author.id, None)
                remove_users_from_game([ctx.author.id])

                if len(rr_view.players) == 1:
                    winner = rr_view.players[0]
                    await rr_view.end_game(winner)
                    return await ctx.send(f"{ctx.author.mention} left RR game. {winner.name} wins by default.")

                if rr_view.current >= len(rr_view.players):
                    rr_view.current = 0

                await rr_view.message.edit(embed=rr_view.get_embed(f"{ctx.author.name} left the game."))
                return await reply(f"{ctx.author.mention} left the active RR game.")

        return await reply("You are not in an RR lobby or active RR game.")

    if action == 'start':
        chosen_id = requested_lobby_id or member_lobby_id
        if not chosen_id:
            return await reply("Specify lobby ID (or be in the lobby): `/rr start <id>`." )
        lobby = server_lobbies.get(chosen_id)
        if not lobby:
            return await reply(f"No RR lobby '{chosen_id}' exists.")
        if ctx.author.id != lobby['host']:
            return await reply("Only the RR host can start the game.")

        players = lobby['players']
        if len(players) < 2:
            return await reply("Need at least 2 players to start.")

        for p in players:
            if p.bot:
                return await reply("All players must be real users not bots.")
            if p.id in player_game and player_game[p.id] != GAME_RR:
                return await reply("All players must not be in another active game.")

        for p in players:
            assign_users_to_game([p.id], GAME_RR)

        # Parent info message should be in parent channel, with basic text.
        if isinstance(ctx.channel, discord.Thread):
            parent_channel = ctx.channel.parent
            thread_channel = ctx.channel
        else:
            parent_channel = ctx.channel
            thread_channel = None

        parent_msg = await parent_channel.send(f"🔫 RR '{chosen_id}' initialized. Game thread will contain the action menu and live updates.")

        if thread_channel is None:
            try:
                thread_channel = await parent_msg.create_thread(name=f"RR {chosen_id}")
                await thread_channel.send(f"ℹ️ Thread created for RR {chosen_id}. Game actions occur here.")
            except Exception:
                return await reply("Failed to create game thread. Please try again.")
        else:
            await thread_channel.send(f"ℹ️ Using existing thread for RR {chosen_id}.")

        rr_view = RRView(players, message=None)
        game_msg = await thread_channel.send(embed=rr_view.get_embed(f"RR {chosen_id} started with {', '.join(p.name for p in players)}"), view=rr_view)
        rr_view.message = game_msg

        for p in players:
            active_fighters[p.id] = rr_view

        server_lobbies.pop(chosen_id, None)
        save_lobbies_state()

        active_games[game_msg.id] = {'view': rr_view}

        return game_msg


    if action == 'status':
        status_id = requested_lobby_id or member_lobby_id
        if status_id:
            lobby = server_lobbies.get(status_id)
            if not lobby:
                return await reply(f"No RR lobby '{status_id}' exists.")
            host_member = guild.get_member(lobby['host'])
            host_mention = host_member.mention if host_member else lobby.get('host_name', 'unknown')
            players_list = ', '.join([p.name for p in lobby['players']])
            return await reply(f"🔫 RR lobby '{status_id}' host: {host_mention}\nPlayers ({len(lobby['players'])}/6): {players_list}\nUse `/rr join {status_id}`, `/rr leave {status_id}`, `/rr start {status_id}`.")

        if server_lobbies:
            lines = []
            for lid, l in server_lobbies.items():
                host_name = guild.get_member(l['host']).name if guild.get_member(l['host']) else 'unknown'
                lines.append(f"{lid}: host={host_name}, players={len(l['players'])}/6")
            return await reply("🔫 Active RR lobbies:\n" + "\n".join(lines))
        return await reply("No RR lobby active. Create one with `/rr create [lobby_id]`.")

    return await reply("RR command usage: `/rr create [id]|join <id>|leave <id>|start <id>|status [id]`.")


def _name_for_deletion(author):
    if isinstance(author, discord.Member):
        return author.mention
    return str(author)

async def get_recent_message_deleter(guild, channel):
    if not guild or not guild.me.guild_permissions.view_audit_log:
        return None
    try:
        async for entry in guild.audit_logs(action=discord.AuditLogAction.message_delete, limit=5):
            if entry.target and getattr(entry.target, 'id', None) == channel.id:
                # best guess on who deleted recently in this channel
                return entry.user
    except Exception:
        pass
    return None

@bot.event
async def on_raw_message_delete(payload):
    if payload.message_id not in active_games:
        return

    game_data = active_games.pop(payload.message_id, None)
    if not game_data:
        return

    view = game_data.get('view')
    channel = bot.get_channel(payload.channel_id)
    if not channel:
        return

    deleter = None
    if payload.guild_id:
        guild = bot.get_guild(payload.guild_id)
        if guild:
            deleter = await get_recent_message_deleter(guild, channel)

    deleter_text = f"{_name_for_deletion(deleter)}" if deleter else "someone"
    await channel.send(f"⚠️ {deleter_text} deleted the game message; restoring it now.")

    restored_message = await channel.send(content="🔁 Restored game UI after accidental delete:", embed=view.get_embed() if hasattr(view, 'get_embed') else None, view=view)
    if hasattr(view, 'message'):
        view.message = restored_message
    active_games[restored_message.id] = {'view': view}


@bot.command()
async def force_cancel(ctx, member: discord.Member):
    if not is_admin(ctx.author.id):
        return await ctx.send("🚫 Only the bot owner or bot admins can use /force_cancel.")

    if member.id in active_fighters:
        view = active_fighters[member.id]

        if isinstance(view, DuelView):
            p1, p2 = view.p1, view.p2
            active_fighters.pop(p1.id, None)
            active_fighters.pop(p2.id, None)
            remove_users_from_game([p1.id, p2.id])

            embed = view.get_embed("⏹️ Match force-canceled by Admin.")
            embed.color = discord.Color.greyple()
            if view.message:
                await view.message.edit(content="⚠️ This match has ended with no winner.", embed=embed, view=None)
            view.stop()
            await ctx.send(f"✅ Duel between {p1.name} and {p2.name} has been terminated.")
            return

        if isinstance(view, RPSView):
            p1, p2 = view.p1, view.p2
            active_fighters.pop(p1.id, None)
            active_fighters.pop(p2.id, None)
            remove_users_from_game([p1.id, p2.id])

            if view.message:
                await view.message.edit(content="⚠️ RPS match force-canceled by Admin.", embed=None, view=None)
            view.stop()
            await ctx.send(f"✅ RPS between {p1.name} and {p2.name} has been terminated.")
            return

        if isinstance(view, RRView):
            players = view.players.copy()
            for p in players:
                active_fighters.pop(p.id, None)
            remove_users_from_game([p.id for p in players])

            if view.message:
                await view.message.edit(content="⚠️ RR match force-canceled by Admin.", embed=None, view=None)
            view.stop()
            await ctx.send(f"✅ Russian Roulette game has been terminated.")
            return

        if isinstance(view, UnoGame):
            players = view.players.copy()
            for p in players:
                active_fighters.pop(p.id, None)
            remove_users_from_game([p.id for p in players])
            active_uno_games.pop(view.lobby_id, None)

            if view.status_message:
                try:
                    await view.status_message.edit(content="⚠️ UNO match force-canceled by Admin.", embed=None, view=None)
                except Exception:
                    pass

            await ctx.send(f"✅ UNO game '{view.lobby_id}' has been terminated.")
            return

        if isinstance(view, MafiaGame):
            players = view.players.copy()
            for p in players:
                active_fighters.pop(p.id, None)
            remove_users_from_game([p.id for p in players])
            active_mafia_games.pop(view.lobby_id, None)

            if view.status_message:
                try:
                    await view.status_message.edit(content="⚠️ Mafia match force-canceled by Admin.", embed=None, view=None)
                except Exception:
                    pass

            await ctx.send(f"✅ Mafia game '{view.lobby_id}' has been terminated.")
            return

        # If it was just a pending challenge
        active_fighters.pop(member.id, None)
        await ctx.send(f"✅ Pending status for {member.name} cleared.")
        return

    # If the member is in an RR lobby (queue), cancel that too
    for guild_id, lobbies in rr_lobbies.items():
        for lobby_id, lobby in list(lobbies.items()):
            if any(p.id == member.id for p in lobby['players']):
                lobby['players'] = [p for p in lobby['players'] if p.id != member.id]
                remove_users_from_game([member.id])
                active_fighters.pop(member.id, None)

                if member.id == lobby['host'] and lobby['players']:
                    lobby['host'] = lobby['players'][0].id
                    lobby['host_name'] = lobby['players'][0].name

                if len(lobby['players']) < 2:
                    lobbies.pop(lobby_id, None)
                    await ctx.send(f"✅ RR lobby '{lobby_id}' closed because host left/was force-canceled.")
                else:
                    await ctx.send(f"✅ {member.name} was removed from RR lobby '{lobby_id}' by force-cancel.")

                return

    await ctx.send("That member is not currently in a duel or game.")


async def finalize_cancel(view: DuelView, winner: discord.Member, loser: discord.Member, reason: str):
    active_fighters.pop(view.p1.id, None)
    active_fighters.pop(view.p2.id, None)
    active_games.pop(view.message.id, None) if view.message else None
    view.stop()
    remove_users_from_game([view.p1.id, view.p2.id])

    update_stats(winner, loser, GAME_DUEL)

    final_embed = discord.Embed(title="⏹️ Duel Canceled", color=discord.Color.blue())
    final_embed.add_field(name="Winner", value=winner.name, inline=True)
    final_embed.add_field(name="Loser", value=loser.name, inline=True)
    final_embed.add_field(name="Reason", value=reason, inline=False)
    final_embed.add_field(name="Final HP", value=f"{view.p1.name}: {view.hp[view.p1.id]} | {view.p2.name}: {view.hp[view.p2.id]}", inline=False)

    if view.message:
        try:
            await view.message.edit(content="⚠️ Match canceled and resolved.", embed=final_embed, view=None)
        except:
            pass

    # notify participants
    try:
        await winner.send(f"You were awarded the win via a canceled duel ({reason}).")
    except:
        pass

    try:
        await loser.send(f"You were marked the loser of a canceled duel ({reason}).")
    except:
        pass

@bot.command()
async def lobby(ctx):
    if ctx.guild is None:
        return await ctx.send("Lobby overview is server-only.")

    rr_pending = rr_lobbies.get(ctx.guild.id, {})
    mafia_pending = mafia_lobbies.get(ctx.guild.id, {})
    desc = []

    if mafia_pending:
        desc.append("**Mafia lobbies:**")
        for lid, data in mafia_pending.items():
            desc.append(f"- `{lid}`: host {data.get('host_name','Unknown')} ({len(data.get('players',[]))} players)")
    else:
        desc.append("No pending Mafia lobbies.")

    if rr_pending:
        desc.append("**RR lobbies:**")
        for lid, data in rr_pending.items():
            desc.append(f"- `{lid}`: host {data.get('host_name','Unknown')} ({len(data.get('players',[]))} players)")
    else:
        desc.append("No pending RR lobbies.")

    await ctx.send(embed=discord.Embed(title='Lobby Overview', description='\n'.join(desc), color=discord.Color.dark_gold()))


@bot.command()
async def mafia(ctx, action: str = None, lobby_id: str = None, *, rest: str = None):
    guild = ctx.guild
    action = (action or 'status').lower()
    server_lobbies = mafia_lobbies.setdefault(guild.id if guild else 0, {})
    member_lobby = None
    for lid, lobby in server_lobbies.items():
        if ctx.author in lobby['players']:
            member_lobby = lid
            break

    if action in ('create', 'join', 'start') and ctx.author.id in player_game and player_game[ctx.author.id] != GAME_MAFIA:
        return await ctx.send(f"🚫 You are already in another game ({player_game[ctx.author.id]}), cannot {action} Mafia.")

    if action == 'create':
        if member_lobby:
            return await ctx.send(f"You are already in Mafia lobby '{member_lobby}'.")
        if not user_can_join_game(ctx.author.id):
            return await ctx.send("You are already in another game.")

        lid = normalize_lobby_id(lobby_id or str(random.randint(100, 999)))
        if not lid:
            return await ctx.send("Invalid lobby ID.")
        if lid in server_lobbies:
            return await ctx.send("Lobby ID taken, choose another.")

        server_lobbies[lid] = {'host': ctx.author.id, 'host_name': ctx.author.name, 'players': [ctx.author]}
        assign_users_to_game([ctx.author.id], GAME_MAFIA)
        save_lobbies_state()
        return await ctx.send(f"🟡 Mafia lobby '{lid}' created. Join with `/mafia join {lid}`. Start with `/mafia start {lid}`.")

    if action == 'join':
        if not lobby_id:
            return await ctx.send("Specify lobby ID: `/mafia join <id>`.")
        if member_lobby:
            return await ctx.send(f"You are already in Mafia lobby '{member_lobby}'.")
        if not user_can_join_game(ctx.author.id):
            return await ctx.send("You are already in another game.")

        lobby = server_lobbies.get(lobby_id)
        if not lobby:
            return await ctx.send(f"No Mafia lobby '{lobby_id}'.")
        if ctx.author in lobby['players']:
            return await ctx.send("You are already in this Mafia lobby.")

        lobby['players'].append(ctx.author)
        assign_users_to_game([ctx.author.id], GAME_MAFIA)
        save_lobbies_state()
        return await ctx.send(f"✅ {ctx.author.mention} joined Mafia lobby '{lobby_id}' ({len(lobby['players'])} players).")

    if action in ('leave', 'quit'):
        lid = lobby_id or member_lobby

        active_game = None
        for gid, g in active_mafia_games.items():
            if ctx.author in g.players:
                active_game = g
                break

        if active_game:
            active_game.remove_player(ctx.author)
            remove_users_from_game([ctx.author.id])
            active_fighters.pop(ctx.author.id, None)

            if len(active_game.alive) <= 2:
                await active_game.channel.send(f"🏁 Game ended because player left; mafia or town wins lab check.")
                await active_game.end_game()
                return await ctx.send(f"You left active Mafia game '{active_game.lobby_id}' and game ended.")

            if active_game.status_message:
                await active_game.status_message.edit(embed=active_game.status_embed())
            return await ctx.send(f"You left active Mafia game '{active_game.lobby_id}'.")

        if not lid:
            return await ctx.send("You are not in a Mafia lobby.")

        lobby = server_lobbies.get(lid)
        if not lobby or ctx.author not in lobby['players']:
            return await ctx.send("You are not in that Mafia lobby.")

        lobby['players'].remove(ctx.author)
        remove_users_from_game([ctx.author.id])

        if ctx.author.id == lobby['host'] and lobby['players']:
            lobby['host'] = lobby['players'][0].id
            lobby['host_name'] = lobby['players'][0].name

        if len(lobby['players']) < 3:
            server_lobbies.pop(lid, None)
            save_lobbies_state()
            return await ctx.send(f"Mafia lobby '{lid}' dissolved (too few players).")

        save_lobbies_state()
        return await ctx.send(f"Left Mafia lobby '{lid}'.")

    if action == 'status':
        if not server_lobbies:
            return await ctx.send("No Mafia lobbies.")
        desc = []
        for lid, lobby in server_lobbies.items():
            desc.append(f"- `{lid}` host {lobby['host_name']} ({len(lobby['players'])} players)")
        return await ctx.send(embed=discord.Embed(title='Mafia Lobbies', description='\\n'.join(desc), color=discord.Color.dark_blue()))

    if action == 'start':
        lid = lobby_id or member_lobby
        if not lid:
            return await ctx.send("Specify lobby ID or be in a lobby.")
        lobby = server_lobbies.get(lid)
        if not lobby:
            return await ctx.send(f"No Mafia lobby '{lid}'.")
        if ctx.author.id != lobby['host']:
            return await ctx.send("Only the lobby host can start.")
        if len(lobby['players']) < 3:
            return await ctx.send("Need at least 3 players to start Mafia.")

        game = MafiaGame(guild.id, ctx.channel, ctx.author, lid)
        for p in lobby['players']:
            game.add_player(p)
        if not game.start():
            return await ctx.send("Unable to start Mafia.")

        active_mafia_games[lid] = game
        server_lobbies.pop(lid, None)
        for p in game.players:
            active_games[p.id] = {'view': None}
            active_fighters[p.id] = game

        save_lobbies_state()

        if isinstance(ctx.channel, discord.Thread):
            thread_channel = ctx.channel
        else:
            kickoff = await ctx.send(f"🔪 Mafia '{lid}' started. Thread created for gameplay.")
            thread_channel = await kickoff.create_thread(name=f"Mafia {lid}")

        status_msg = await thread_channel.send(embed=game.status_embed())
        game.status_message = status_msg
        game.channel = thread_channel

        await ctx.send(f"✅ Mafia '{lid}' started in thread {thread_channel.mention}.")
        await game.send_mafia_menu()
        return

    if action == 'vote':
        return await ctx.send('Voting is now handled by buttons in the game thread. Use the vote buttons during voting phase.')

    return await ctx.send("Unknown Mafia action. Use /mafia status/create/join/start/leave")



async def uno_turn_timer(game: UnoGame):
    try:
        while game.started and game.players:
            now = asyncio.get_event_loop().time()
            elapsed = now - game.last_action_time
            player = game.current_player()
            if elapsed >= 60:
                game.draw(player.id, 1)
                await game.channel.send(f"⏰ {player.mention} timed out, drew 1 card.")
                game.advance_turn(1)
                if game.status_message:
                    await game.status_message.edit(embed=game.status_embed())
            elif elapsed >= 45 and not game.notified:
                game.notified = True
                await game.channel.send(f"⏰ {player.mention}, you have 15s left.")
            await asyncio.sleep(5)
    except asyncio.CancelledError:
        pass


@bot.command()
async def cancel(ctx):
    if ctx.author.id not in active_fighters:
        return await ctx.send("You are not currently in an active duel.")

    view = active_fighters.get(ctx.author.id)
    if not isinstance(view, DuelView):
        return await ctx.send("You have no running duel to cancel right now.")

    opponent = view.p2 if ctx.author.id == view.p1.id else view.p1
    status = format_duel_snapshot(view)
    text = (
        f"🛑 Duel cancel request from {ctx.author.name} ({ctx.author.id})\n"
        f"Opponent: {opponent.name} ({opponent.id})\n"
        f"{status}\n"
        f"Auto resolving now with built-in rules (no owner interaction required)."
    )

    await send_bot_log(text)
    auto_winner, auto_loser, reason = determine_auto_winner(view, ctx.author)
    await finalize_cancel(view, auto_winner, auto_loser, f"Auto decision: {reason}")

    await ctx.send(f"✅ Duel canceled and resolved. Winner: {auto_winner.name} | Loser: {auto_loser.name} | Reason: {reason}")
    await send_bot_log(f"Auto-resolved duel: {auto_winner.name} wins ({reason}).")

@bot.command()
async def leaderboard(ctx, mode: str = 'overall'):
    if not stats:
        return await ctx.send("No stats found.")

    mode = mode.lower()
    field = 'wins'
    title = '🏆 Top Fighters (Total Wins)'

    if mode in ['duel', 'rps', 'rr', 'mafia', 'town']:
        field = f'wins_{mode}'
        title = f'🏆 Top {mode.upper()} Fighters'
    elif mode in ['level', 'server']:
        field = 'level'
        title = '🏆 Top Fighters (Level)'

    if field == 'level':
        top = sorted(stats.items(), key=lambda item: item[1].get('level', 1), reverse=True)[:5]
        leader_text = "\n".join([
            f"**Lvl {data.get('level',1)}{'++' if is_admin(int(uid)) else ''}** {data['name']}: {data.get('wins',0)} wins"
            for uid, data in top
        ])
    else:
        top = sorted(stats.items(), key=lambda item: item[1].get(field, 0), reverse=True)[:5]
        leader_text = "\n".join([
            f"**Lvl {data.get('level',1)}{'++' if is_admin(int(uid)) else ''}** {data['name']}: {data.get(field,0)}"
            for uid, data in top
        ])

    await ctx.send(embed=discord.Embed(title=title, description=leader_text, color=discord.Color.gold()))

@bot.command()
async def stats_check(ctx, member: discord.Member = None):
    target = member or ctx.author
    d = stats.get(str(target.id), {
        "wins": 0,
        "streak": 0,
        "highest_streak": 0,
        "level": 1,
        "xp": 0,
        "wins_duel": 0,
        "wins_rps": 0,
        "wins_rr": 0,
        "wins_mafia": 0,
        "wins_town": 0,
        "losses_mafia": 0,
        "losses_town": 0,
        "games_duel": 0,
        "games_rps": 0,
        "games_rr": 0,
        "games_mafia": 0,
    })

    level_marker = "++" if is_admin(target.id) else ""
    emb = discord.Embed(title=f"📊 {target.name} — Villain Stats", color=discord.Color.blue())
    emb.add_field(name="Progress", value=(
        f"**Level:** {d.get('level',1)}{level_marker}\n"
        f"**XP:** {d.get('xp',0)}/{d.get('level',1)*100}\n"
        f"**Win Streak:** {d.get('streak',0)}\n"
        f"**Best Streak:** {d.get('highest_streak',0)}"
    ), inline=False)
    emb.add_field(name="Performance", value=(
        f"**Total Wins:** {d.get('wins',0)}\n"
        f"**Duel Wins:** {d.get('wins_duel',0)}\n"
        f"**RPS Wins:** {d.get('wins_rps',0)}\n"
        f"**RR Wins:** {d.get('wins_rr',0)}"
    ), inline=True)
    emb.add_field(name="Mafia Record", value=(
        f"**Mafia Wins:** {d.get('wins_mafia',0)}\n"
        f"**Town Wins:** {d.get('wins_town',0)}\n"
        f"**Mafia Losses:** {d.get('losses_mafia',0)}\n"
        f"**Town Losses:** {d.get('losses_town',0)}"
    ), inline=True)
    emb.add_field(name="Games Played", value=(
        f"**Duel:** {d.get('games_duel',0)}\n"
        f"**RPS:** {d.get('games_rps',0)}\n"
        f"**RR:** {d.get('games_rr',0)}\n"
        f"**Mafia:** {d.get('games_mafia',0)}"
    ), inline=False)
    await ctx.send(embed=emb)

@bot.command()
async def game_state(ctx, member: discord.Member = None):
    target = member or ctx.author
    pg = player_game.get(target.id)
    af = active_fighters.get(target.id)
    mg = None
    for lid, g in active_mafia_games.items():
        if target in g.players:
            mg = lid
            break
    await ctx.send(
        f"Game state for {target.name}: player_game={pg}, active_fighters={'set' if af else 'none'}, active_mafia={mg or 'none'}"
    )

@bot.command()
async def streaks(ctx):
    if not stats: return await ctx.send("No stats found.")
    top = sorted(stats.values(), key=lambda x: x.get('highest_streak', 0), reverse=True)[:5]
    streak_text = "\n".join([f"**{u['name']}**: {u.get('highest_streak', 0)} Streak" for u in top])
    await ctx.send(embed=discord.Embed(title="🔥 Highest Streaks Leaderboard", description=streak_text, color=discord.Color.orange()))


def build_help_embed():
    emb = discord.Embed(title=f"{BOT_NAME} — Fight Club Help", color=discord.Color.green())
    emb.description = (
        "Villain is the server game bot for duels, RPS, RR, Mafia, and more.\n"
        "Use `/` commands in supported servers. Admin controls remain `,e` in DM only.\n"
        "Want full command details? Use `/info command:<name>`."
    )
    emb.add_field(name="Core Battles", value=(
        "`/duel @user` — challenge someone to a 1v1 duel.\n"
        "`/rps @user` — start Rock-Paper-Scissors (RPS).\n"
        "`/cancel` — auto-resolve your current duel."
    ), inline=False)
    emb.add_field(name="Server Games", value=(
        "`/rr create` — create a Russian Roulette lobby (RR).\n"
        "`/rr join <id>` — join a lobby.\n"
        "`/rr start <id>` — start the RR game.\n"
        "`/rr status [id]` — view lobby status.\n"
        "`/mafia create` — create a Mafia lobby.\n"
        "`/mafia join <id>` — join Mafia.\n"
        "`/mafia start <id>` — start Mafia in a thread."
    ), inline=False)
    emb.add_field(name="Stats & Rankings", value=(
        "`/stats_check [@user]` — show player stats and streaks.\n"
        "`/leaderboard [overall|duel|rps|rr|level]` — top performers.\n"
        "`/streaks` — highest streak leaderboard."
    ), inline=False)
    emb.add_field(name="Admin Support", value=(
        "Admin commands are only available via `,e` in DMs, not slash commands.\n"
        "Example: `,e help`, `,e force_cancel @user`, `,e broadcast <message>`."
    ), inline=False)
    emb.add_field(name="Reminder", value="Only one active game per player at a time. Choose the right game style and keep matches fair.", inline=False)
    emb.add_field(name="Support Server", value=SUPPORT_SERVER_INVITE, inline=False)
    emb.set_footer(text=f"{BOT_NAME} — Villain Support")
    return emb


@bot.command(name='help')
async def _help(ctx, topic: str = None):
    if topic:
        sub = topic.lower()
        if sub == 'uno':
            emb = discord.Embed(title='UNO Help', color=discord.Color.green())
            emb.description = (
                "`/uno create [id]` - create UNO lobby\n"
                "`/uno join <id>` - join UNO lobby\n"
                "`/uno start [id]` - start UNO game\n"
                "`/uno leave` / `/uno quit` - leave lobby/game\n"
                "`/uno status` - show lobby status\n"
                "`/uno play <index>` - play card from your hand\n"
                "`/uno draw` - draw a card\n"
                "`/uno uno` - shout UNO when one card left\n"
                "`/uno call @player` - call someone who forgot UNO\n"
                "`/uno color <red|green|blue|yellow>` - set wild color when asked\n"
            )
            return await ctx.send(embed=emb)
        if sub == 'mafia':
            emb = discord.Embed(title='Mafia Help', color=discord.Color.green())
            emb.description = (
                "`/mafia create [id]` - create Mafia lobby\n"
                "`/mafia join <id>` - join Mafia lobby\n"
                "`/mafia start [id]` - start Mafia game\n"
                "`/mafia leave` / `/mafia quit` - leave lobby/game\n"
                "`/mafia status` - show lobby status\n"
                "`/mafia` uses button votes in thread during voting phase\n"
            )
            return await ctx.send(embed=emb)
    await ctx.send(embed=build_help_embed())


@bot.command(name='info')
async def info_cmd(ctx, *, command: str = None):
    if not command:
        return await ctx.send("Use `/info command:<name>` to get detailed command help.")

    text = format_info_text(command)
    if not text:
        return await ctx.send("Could not parse the command. Try `/info command:duel`.")
    return await ctx.send(text)


async def run_text_command_as_slash(interaction: discord.Interaction, command_name: str, **kwargs):
    await interaction.response.defer()
    ctx = InteractionContext(interaction)
    command = bot.get_command(command_name)
    if not command:
        return await interaction.followup.send(f"Unknown command: {command_name}")
    try:
        await command.callback(ctx, **kwargs)
    except Exception as e:
        traceback.print_exc()
        try:
            await interaction.followup.send(f"Command `{command_name}` failed to execute: {type(e).__name__}: {e}")
        except Exception:
            pass


@bot.event
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    traceback.print_exc()
    msg = f"Command failed to execute: {type(error).__name__}: {error}"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception:
        pass


@bot.tree.command(name='info', description='Get detailed help for one or more commands.')
@app_commands.describe(command='Command name or commands:list')
async def info_slash(interaction: discord.Interaction, command: str):
    await interaction.response.defer()
    text = format_info_text(command)
    if not text:
        return await interaction.followup.send("Could not parse that command. Try `/info command:duel`.")
    await interaction.followup.send(text)


@bot.tree.command(name='help', description='Show the Villain command help menu.')
@app_commands.describe(topic='Optional help topic like mafia or uno')
async def help_slash(interaction: discord.Interaction, topic: str = None):
    await interaction.response.defer()
    ctx = InteractionContext(interaction)
    await bot.get_command('help').callback(ctx, topic=topic)


@bot.tree.command(name='duel', description='Challenge another player to a duel.')
@app_commands.describe(opponent='Opponent to duel')
async def duel_slash(interaction: discord.Interaction, opponent: discord.Member):
    await run_text_command_as_slash(interaction, 'duel', opponent=opponent)


@bot.tree.command(name='rps', description='Start a rock-paper-scissors match.')
@app_commands.describe(opponent='Opponent for RPS')
async def rps_slash(interaction: discord.Interaction, opponent: discord.Member):
    await run_text_command_as_slash(interaction, 'rps', opponent=opponent)


@bot.tree.command(name='cancel', description='Cancel your active duel and auto-resolve it.')
async def cancel_slash(interaction: discord.Interaction):
    await run_text_command_as_slash(interaction, 'cancel')


@bot.tree.command(name='force_cancel', description='Admin-only command to force cancel a user game.')
@app_commands.describe(member='Member whose game to terminate')
async def force_cancel_slash(interaction: discord.Interaction, member: discord.Member):
    await run_text_command_as_slash(interaction, 'force_cancel', member=member)


@bot.tree.command(name='stats_check', description='Show a player\'s game stats.')
@app_commands.describe(member='Member to inspect')
async def stats_check_slash(interaction: discord.Interaction, member: discord.Member = None):
    await run_text_command_as_slash(interaction, 'stats_check', member=member)


@bot.tree.command(name='game_state', description='See the active game state for a player.')
@app_commands.describe(member='Member to inspect')
async def game_state_slash(interaction: discord.Interaction, member: discord.Member = None):
    await run_text_command_as_slash(interaction, 'game_state', member=member)


@bot.tree.command(name='leaderboard', description='Show the leaderboard by category.')
@app_commands.describe(mode='Leaderboard category: overall, duel, rps, rr, level')
@app_commands.choices(mode=[
    app_commands.Choice(name='overall', value='overall'),
    app_commands.Choice(name='duel', value='duel'),
    app_commands.Choice(name='rps', value='rps'),
    app_commands.Choice(name='rr', value='rr'),
    app_commands.Choice(name='level', value='level'),
])
async def leaderboard_slash(interaction: discord.Interaction, mode: str = 'overall'):
    await run_text_command_as_slash(interaction, 'leaderboard', mode=mode)


@bot.tree.command(name='streaks', description='Show the top win streaks leaderboard.')
async def streaks_slash(interaction: discord.Interaction):
    await run_text_command_as_slash(interaction, 'streaks')


@bot.tree.command(name='lobby', description='Show open RR and Mafia lobbies in this server.')
async def lobby_slash(interaction: discord.Interaction):
    await run_text_command_as_slash(interaction, 'lobby')


@bot.tree.command(name='rr', description='Russian Roulette lobby and game commands.')
@app_commands.describe(action='RR action', lobby_id='Lobby ID if needed')
@app_commands.choices(action=[
    app_commands.Choice(name='status', value='status'),
    app_commands.Choice(name='create', value='create'),
    app_commands.Choice(name='join', value='join'),
    app_commands.Choice(name='leave', value='leave'),
    app_commands.Choice(name='start', value='start'),
])
async def rr_slash(interaction: discord.Interaction, action: str = 'status', lobby_id: str = None):
    await run_text_command_as_slash(interaction, 'rr', action=action, lobby_id=lobby_id)


@bot.tree.command(name='mafia', description='Mafia lobby and game commands.')
@app_commands.describe(action='Mafia action', lobby_id='Lobby ID if needed')
@app_commands.choices(action=[
    app_commands.Choice(name='status', value='status'),
    app_commands.Choice(name='create', value='create'),
    app_commands.Choice(name='join', value='join'),
    app_commands.Choice(name='leave', value='leave'),
    app_commands.Choice(name='start', value='start'),
])
async def mafia_slash(interaction: discord.Interaction, action: str = 'status', lobby_id: str = None):
    await run_text_command_as_slash(interaction, 'mafia', action=action, lobby_id=lobby_id)


@bot.event
async def on_message(message):
    if message.author.bot:
        return

    content = message.content.strip()
    mention_forms = {
        bot.user.mention,
        f"<@{bot.user.id}>",
        f"<@!{bot.user.id}>"
    }

    low = content.lower()

    if message.channel.type == discord.ChannelType.private:
        if 'villain' in low:
            await message.channel.send("I am a villain not a monster")
            return

        if low in ['no more updates', 'no more update', 'stop updates', 'unsubscribe']:
            await normalize_stats_player(message.author)
            stats[str(message.author.id)]['opt_out_dms'] = True
            save_stats()
            await message.channel.send("✅ You will no longer receive broadcast DMs. To opt back in, DM me 'give me updates'.")
            return

        if low in ['give me updates', 'please send updates', 'subscribe updates', 'notify me']:
            await normalize_stats_player(message.author)
            stats[str(message.author.id)]['opt_out_dms'] = False
            save_stats()
            await message.channel.send("✅ Broadcasts re-enabled. You will receive future updates. To opt out again, DM me 'no more updates'.")
            return

    if message.channel.type == discord.ChannelType.private:
        if low in ['no more updates', 'no more update', 'stop updates', 'unsubscribe']:
            await normalize_stats_player(message.author)
            stats[str(message.author.id)]['opt_out_dms'] = True
            save_stats()
            await message.channel.send("✅ You will no longer receive broadcast DMs. To opt back in, DM me 'give me updates'.")
            return

        if low in ['give me updates', 'please send updates', 'subscribe updates', 'notify me']:
            await normalize_stats_player(message.author)
            stats[str(message.author.id)]['opt_out_dms'] = False
            save_stats()
            await message.channel.send("✅ Broadcasts re-enabled. You will receive future updates. To opt out again, DM me 'no more updates'.")
            return

        if low in ['you saved me but why?', 'you saved me but why', 'you saved me, but why?', 'you saved me, but why']:
            await message.channel.send("Because you asked for a villain, and villains always leave you wondering.")
            return

        if content in mention_forms:
            await message.channel.send(embed=build_help_embed())
            return

    await bot.process_commands(message)


@bot.event
async def on_guild_join(guild):
    owner = bot.get_user(OWNER_ID) or await bot.fetch_user(OWNER_ID)
    if owner:
        try:
            await owner.send(f"✅ Joined new server: {guild.name} (ID: {guild.id}), {guild.member_count} members.")
        except Exception:
            pass


@bot.command(name='e')
async def owner_admin(ctx, cmd: str = None, *args):
    global stats
    if ctx.author.id != OWNER_ID and ctx.author.id not in ADMIN_IDS:
        return await ctx.send("🚫 Only the bot owner or bot admins can use ,e commands.")

    if ctx.guild is not None:
        return await ctx.send("🚫 Admin panel commands are allowed in DMs only.")

    if not cmd:
        return await ctx.send("Usage: `,e <command> [args...]`. Available: help, force_cancel, reload_stats, save_stats, ping, add_admin, remove_admin, list_admins, echo.")

    cmd = cmd.lower()

    if cmd == 'force_cancel':
        if not args:
            return await ctx.send("Usage: `,e force_cancel @user`.")
        try:
            member = await commands.MemberConverter().convert(ctx, args[0])
        except Exception:
            return await ctx.send("Could not resolve member for force_cancel.")
        await ctx.invoke(bot.get_command('force_cancel'), member=member)
        return

    if cmd == 'reload_stats':
        stats = load_stats()
        return await ctx.send("✅ Stats reloaded.")

    if cmd == 'save_stats':
        save_stats()
        return await ctx.send("✅ Stats saved.")

    if cmd == 'ping':
        return await ctx.send("🏓 Pong, owner!")

    if cmd == 'echo':
        if len(args) < 3:
            return await ctx.send("Usage: `,e echo <server_id> <channel_id> <message>` or `,e echo <server_id> <channel_id> <thread_id> <message>`.")
        
        try:
            guild_id = int(args[0])
            channel_id = int(args[1])
        except ValueError:
            return await ctx.send("Invalid server or channel ID. Use numeric Discord IDs.")

        thread_id = None
        message_start_idx = 2
        
        # Check if args[2] is a thread ID (numeric) or a message (text)
        try:
            potential_thread_id = int(args[2])
            # If we have 4+ args and args[2] is numeric, treat it as thread_id
            if len(args) >= 4:
                thread_id = potential_thread_id
                message_start_idx = 3
            else:
                # If only 3 args and args[2] is numeric, it's ambiguous but treat as message
                message_start_idx = 2
        except ValueError:
            # args[2] is text, so it's part of the message
            message_start_idx = 2

        message_text = ' '.join(args[message_start_idx:]).strip()
        if not message_text:
            return await ctx.send("Message cannot be empty.")

        guild = bot.get_guild(guild_id)
        if guild is None:
            return await ctx.send(f"Could not find guild with ID {guild_id}.")

        channel = bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await bot.fetch_channel(channel_id)
            except Exception:
                channel = None
        if channel is None:
            return await ctx.send(f"Could not find channel with ID {channel_id}.")

        target = channel
        if thread_id is not None:
            thread = bot.get_channel(thread_id)
            if thread is None:
                try:
                    thread = await bot.fetch_channel(thread_id)
                except Exception:
                    thread = None
            if thread is None:
                return await ctx.send(f"Could not find thread with ID {thread_id}.")
            if not isinstance(thread, discord.Thread):
                return await ctx.send("Provided thread ID is not a thread.")
            target = thread

        try:
            await target.send(message_text)
            return await ctx.send(f"✅ Message sent to <#{target.id}>.")
        except Exception as exc:
            return await ctx.send(f"Failed to send message: {exc}")

    if cmd == 'help':
        return await ctx.send(
            "Owner admin panel commands (DM-only):\n"
            "- `,e help` - this message\n"
            "- `,e force_cancel @user` - force-cancel active game.\n"
            "- `,e echo <server_id> <channel_id> <message>` - send a message to a channel.\n"
            "- `,e echo <server_id> <channel_id> <thread_id> <message>` - send a message to a thread.\n"
            "- `,e reload_stats` / `,e save_stats` - stats file operations.\n"
            "- `,e add_admin <user_id>` / `,e remove_admin <user_id>` - manage bot admins.\n"
            "- `,e list_admins` - view current admin IDs and ++ markers.\n"
            "- `,e status` - show active games/lobbies and bot uptime.\n"
            "- `,e shutdown` - safely stop the bot.\n"
            "- `,e broadcast <message>` - DM every user in stats DB.\n"
            "- `,e cheats ...` - debug/fix utilities for lobbies/stats/games."
        )

    if cmd == 'add_admin':
        if not args:
            return await ctx.send("Usage: `,e add_admin <user_id>`.")
        try:
            target_id = int(args[0])
        except ValueError:
            return await ctx.send("Invalid ID format. Use numeric Discord user ID.")

        ADMIN_IDS.add(target_id)
        save_admins()
        return await ctx.send(f"✅ Added admin: <@{target_id}> ({target_id})")

    if cmd == 'remove_admin':
        if not args:
            return await ctx.send("Usage: `,e remove_admin <user_id>`.")
        try:
            target_id = int(args[0])
        except ValueError:
            return await ctx.send("Invalid ID format. Use numeric Discord user ID.")

        if target_id == OWNER_ID:
            return await ctx.send("🚫 Cannot remove owner from admins.")

        ADMIN_IDS.discard(target_id)
        save_admins()
        return await ctx.send(f"✅ Removed admin: <@{target_id}> ({target_id})")

    if cmd == 'list_admins':
        lines = []
        for aid in sorted(ADMIN_IDS):
            role = "Owner++" if aid == OWNER_ID else "Admin++"
            lines.append(f"<@{aid}> ({aid}) - {role}")
        return await ctx.send("\n".join(lines) or "No admins configured.")

    if cmd == 'status':
        rr_count = sum(len(l) for l in rr_lobbies.values())
        mafia_count = sum(len(l) for l in mafia_lobbies.values())
        games_active = len(active_mafia_games) + len([u for u in active_games if active_games[u]])
        no_updates = sum(1 for v in stats.values() if v.get('opt_out_dms'))
        return await ctx.send(
            f"🟢 Status:\n- RR lobbies: {rr_count}\n- Mafia lobbies: {mafia_count}\n- Active Mafia games: {len(active_mafia_games)}\n- Active games total: {games_active}\n- No updates opted-out: {no_updates}"
        )

    if cmd == 'shutdown':
        await ctx.send("🛑 Shutting down bot (owner/admin issued).")
        await bot.close()
        return

    if cmd == 'broadcast':
        parts = ctx.message.content.split(' ', 2)
        if len(parts) < 3:
            return await ctx.send("Usage: `,e broadcast <message>`.")
        text = parts[2]
        sent = 0
        failed = 0
        skipped = 0
        for uid in list(stats.keys()):
            try:
                if stats.get(uid, {}).get('opt_out_dms'):
                    skipped += 1
                    continue
                user = bot.get_user(int(uid)) or await bot.fetch_user(int(uid))
                if user:
                    embed = discord.Embed(description=text, color=0x00ff00)
                    view = DMOptOutView(user)
                    await user.send(embed=embed, view=view)
                    sent += 1
                else:
                    failed += 1
            except Exception:
                failed += 1
        return await ctx.send(f"✅ Broadcast sent to {sent} users, skipped {skipped} opted-out, failed to {failed} users.")

    if cmd == 'cheats':
        if not args:
            return await ctx.send(
                "Cheats available:\n"
                "- `,e cheats reset_user <user_id>` - reset user stats and game state.\n"
                "- `,e cheats clear_lobbies` - drop all RR/Mafia lobbies.\n"
                "- `,e cheats reload_all` - reload stats and lobbies from disk.\n"
                "- `,e cheats wipe_games` - wipe active state maps (force reset)."
            )

        sub = args[0].lower()
        if sub == 'reset_user' and len(args) >= 2:
            try:
                target_id = str(int(args[1]))
            except ValueError:
                return await ctx.send("Invalid ID format; must be numeric.")
            stats.pop(target_id, None)
            save_stats()
            remove_users_from_game([int(target_id)])
            return await ctx.send(f"✅ Reset stats and active state for {target_id}.")

        if sub == 'clear_lobbies':
            rr_lobbies.clear()
            mafia_lobbies.clear()
            save_lobbies_state()
            return await ctx.send("✅ RR and Mafia lobbies cleared.")

        if sub == 'reload_all':
            stats = load_stats()
            load_lobbies_state()
            return await ctx.send("✅ Reloaded stats and lobby state from files.")

        if sub == 'wipe_games':
            active_uno_games.clear()
            active_mafia_games.clear()
            active_games.clear()
            player_game.clear()
            active_fighters.clear()
            return await ctx.send("✅ Cleared all in-memory live game states.")

        return await ctx.send("Unknown cheats command. Use `,e cheats` for options.")

    return await ctx.send(f"Unknown owner command: {cmd}")


# Switched from bot.run('YOUR_TOKEN_HERE') to an .env solution
bot.run(os.getenv("DISCORD_TOKEN"))