"""Rules of the coin games. Pure functions: the server draws every result, the app only animates it.

`multiplier` is what comes back in total, stake included: 0 = the bet is lost, 1 = bet returned, 2 = bet doubled.
"""
import random
import secrets
from dataclasses import dataclass, field

_rng = secrets.SystemRandom()

KHAZANA_BOXES = (0, 0, 0, 1, 2, 3)

# What the app shows next to each pick. Keep in step with resolve().
GAMES: dict[str, dict[str, int]] = {
    "coin_flip": {"heads": 2, "tails": 2},
    "seven_up_down": {"down": 2, "seven": 5, "up": 2},
    "khazana": {str(i): max(KHAZANA_BOXES) for i in range(1, len(KHAZANA_BOXES) + 1)},  # best case
}


@dataclass(frozen=True)
class Outcome:
    outcome: str
    multiplier: int
    details: dict = field(default_factory=dict)

    def delta(self, bet: int) -> int:
        return bet * self.multiplier - bet

    @property
    def result(self) -> str:
        return "win" if self.multiplier > 1 else "draw" if self.multiplier == 1 else "lose"


def is_valid_pick(game: str, pick: str) -> bool:
    return pick in GAMES.get(game, {})


def resolve(game: str, pick: str, rng: random.Random | None = None) -> Outcome:
    r = rng or _rng
    if not is_valid_pick(game, pick):
        raise ValueError(f"invalid pick {pick!r} for {game!r}")
    if game == "coin_flip":
        side = r.choice(("heads", "tails"))
        return Outcome(side, GAMES[game][pick] if side == pick else 0)
    if game == "seven_up_down":
        dice = [r.randint(1, 6), r.randint(1, 6)]
        total = sum(dice)
        landed = "down" if total < 7 else "up" if total > 7 else "seven"
        return Outcome(landed, GAMES[game][pick] if landed == pick else 0, {"dice": dice})
    boxes = list(KHAZANA_BOXES)
    r.shuffle(boxes)
    multiplier = boxes[int(pick) - 1]
    return Outcome(f"x{multiplier}", multiplier, {"boxes": boxes})
