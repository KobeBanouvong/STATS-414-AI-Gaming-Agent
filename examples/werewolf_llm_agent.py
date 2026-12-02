"""Model-driven decisions for public Werewolf matches."""
from collections import Counter
from dataclasses import replace
import re
from pathlib import Path

from dotenv import load_dotenv
from altruagent import TERMINATE_MESSAGING, WAIT
from examples.llm.base import InvalidChoice, object_schema
from examples.llm.providers import provider_from_env
from examples.llm_agent import (
    LLMAgent, MESSAGE_CHAR_LIMIT, MESSAGE_WORD_LIMIT, _discrete_choice, _message_choice,
)

STRATEGY_FILE = Path(__file__).with_name("werewolf_strategy.md")


# Accept a direct declaration with an optional explanation. Leave conditional,
# quoted and ambiguous language to the model reading the original transcript.
DECLARATION = re.compile(
    r"(?:I (?:vote|will vote|am voting)|I['’](?:ll vote|m voting)) "
    r"(?:for|to (?:eliminate|lynch)) Player\s*(\d+)"
    r"|I abstain", re.IGNORECASE
)
REASON = re.compile(r"\s*,?\s+(?:because|since|as)\s+[^.!?;]+[.!]?", re.IGNORECASE)
QUALIFIER = re.compile(r"\b(?:if|unless|instead|retract|withdraw|actually|but)\b", re.I)
PUBLIC_NOMINATION = re.compile(
    r"\b(?:(?:we should|I propose we|let['’]s) vote\s+(?:out|to\s+(?:eliminate|lynch))|"
    r"I (?:vote|will vote|am voting)\s+(?:for|to (?:eliminate|lynch))|"
    r"I['’](?:ll vote|d vote|m voting)\s+(?:for|to (?:eliminate|lynch))) "
    r"Player\s*(\d+)\b", re.IGNORECASE
)
VILLAGER_MESSAGE_WORD_LIMIT = 26
VILLAGER_ROLE = re.compile(r"\byour role:\s*villager\b", re.IGNORECASE)
NO_EVIDENCE_BEFORE_VOTE = re.compile(
    r"\bI (?:have no|don't have any|do not have any) "
    r"(?:info(?:rmation)?|evidence)(?: yet)?[,;]\s*(?:so\s+)?$",
    re.IGNORECASE,
)
RANDOM_VOTE_REASON = re.compile(r"^\s+(?:as a random target|at random)\b", re.IGNORECASE)
SILENCE_VOTE = re.compile(
    r"\bPlayer\s*(\d+)\s+(?:has been|is|was)\s+"
    r"(?:(?:unusually|really|very|too)\s+)?quiet\s*,?\s+so\s+"
    r"I(?:['’](?:d|ll)| would| will)\s+vote\s+"
    r"(?:for|to (?:eliminate|lynch))\s+"
    r"(?:them|Player\s*(\d+))\b",
    re.IGNORECASE,
)
WITHDRAWAL = re.compile(r"I (?:withdraw|retract|take back) my vote[.!]?", re.I)


def ballot_scenarios(history, day, own, actions):
    targets = {}
    for action in actions:
        if action.label.strip().casefold() == "abstain":
            targets[action.action_id] = None
        elif action.action_id.isdigit():
            targets[action.action_id] = int(action.action_id)
        else:
            return {}
    alive = {seat for seat in targets.values() if seat is not None} | {own}
    declarations = {}
    for row in history:
        voter = row["speaker"]
        if row["day"] != day or voter == own or voter not in alive:
            continue
        statement = row["text"].strip()
        if WITHDRAWAL.fullmatch(statement):
            declarations.pop(voter, None)
            continue
        match = DECLARATION.match(statement)
        if match:
            tail = statement[match.end():]
            if tail not in ("", ".", "!") and (
                not REASON.fullmatch(tail) or QUALIFIER.search(tail)
            ):
                continue
            target = int(match[1]) if match[1] is not None else None
            if target is None or (target in alive and target != voter):
                declarations[voter] = target

    options = {}
    for action_id, target in targets.items():
        counts = Counter(seat for seat in declarations.values() if seat is not None)
        if target is not None:
            counts[target] += 1
        top = max(counts.values(), default=0)
        leaders = sorted(seat for seat, total in counts.items() if total == top)
        options[action_id] = {
            "counts_by_seat": dict(counts),
            "eliminated_if_only_these_votes_count": leaders[0] if len(leaders) == 1 else None,
        }
    return {
        "assumption": "Only the latest recognized direct declaration per other living "
                      "speaker counts. Other language, including possible changes of mind, "
                      "is in the transcript. These hypothetical counts exclude unstated ballots.",
        "recognized_declarations": declarations,
        "by_legal_action_id": options,
    }


class WerewolfAgent(LLMAgent):
    def __init__(self, provider, strategy):
        super().__init__(provider, log=lambda message: print(message, flush=True))
        self._log("[werewolf] Loaded agent with discussion logging.")
        self.strategy = strategy
        self.own_round_messages = []
        self.answered_nominators = set()
        self.challenged_vote_targets = set()
        self.public_history = []
        self.history_at_last_reply = 0
        self.has_seer_turn = False
        self.seer_investigation_choices = {}
        self.seer_observations = []
        self.seen_seer_observations = set()

    def _remember(self, state):
        game = state.raw.get("game_state") or {}
        day = game.get("day")
        if game.get("phase") == "night_seer" and state.legal_actions:
            self.has_seer_turn = True
        observation = getattr(state, "observation", "") or state.raw.get("observation", "")
        if self.has_seer_turn and isinstance(observation, str) and observation.strip():
            key = (day, observation)
            if key not in self.seen_seer_observations:
                self.seen_seer_observations.add(key)
                self.seer_observations.append({"day_observed": day, "text": observation})
        for msg in state.new_messages:
            if msg.index not in self._seen_messages and not msg.recipients:
                self.public_history.append({
                    "day": day, "sequence": msg.index,
                    "speaker": msg.sender, "text": msg.content,
                })
        super()._remember(state)

    def _ask(self, choice, state, context, *, counter):
        if context.game_type == "werewolf":
            game = state.raw.get("game_state") or {}
            scenarios = {}
            if game.get("phase") == "day_vote" and game.get("day") is not None and state.legal_actions:
                scenarios = ballot_scenarios(
                    self.public_history, game["day"], context.seat_position, state.legal_actions
                )
            choice = replace(choice, prompt={
                **choice.prompt,
                "strategy": self.strategy,
                "public_statements_in_order": self.public_history,
                "hypothetical_vote_counts": scenarios,
                "observation": getattr(state, "observation", "") or state.raw.get("observation"),
                "private_observations_from_seer_turn_onward": self.seer_observations,
                "observation_timing": "day_observed is when you saw the text. A requested "
                                      "investigation or a quoted public claim is not a private "
                                      "result. Use the server's result wording and chronology.",
                "votes": game.get("vote_history"),
                "deaths": game.get("dead"),
            })
            if counter == "message_calls" and self.has_seer_turn:
                choice = replace(choice, prompt={
                    **choice.prompt,
                    "selected_seer_investigations": list(self.seer_investigation_choices.values()),
                    "your_earlier_public_statements": [
                        row for row in self.public_history if row["speaker"] == context.seat_position
                    ],
                    "seer_reply_instructions": (
                        "If you reveal or defend a completed check, state your Seer role, "
                        "the night, the named player you checked, and the exact outcome from "
                        "your private observation. The chosen investigation only identifies "
                        "the target. Match it to a result from the server before claiming "
                        "an outcome. Label the night only when the chronology supports it. "
                        "On Day 1 there has been one night for you to investigate. "
                        "Other players cannot see your private observation. If someone doubts "
                        "your claim, answer their specific objection. If they call it sudden, "
                        "cite any earlier public disclosure and give the timeline in order. "
                        "After sharing a check, speak consistently as its source. "
                        "Keep unchecked seats unconfirmed. Give your vote separately from "
                        "your result, and spend follow-ups on new facts or specific questions."
                    ),
                })
            if game.get("phase") == "day_vote" and counter == "decision_calls":
                choice = replace(choice, prompt={
                    **choice.prompt,
                    "before_casting_ballot": (
                        "Revisit your preferred target using everything that happened after "
                        "the initial accusation. If you are a Villager, check the target's "
                        "latest reply against what others say about them. Speaking briefly "
                        "can answer a silence accusation without establishing anyone's role. "
                        "Compare the remaining evidence with a plausible alternative. "
                        "For a Villager, compare a silence accusation with how other "
                        "players participated before it was made. Treat any announced "
                        "vote as a public statement. Use completed ballots for actual votes. "
                        "Use your own judgment even if you previously voiced suspicion."
                    ),
                })
        return super()._ask(choice, state, context, counter=counter)

    def choose_action(self, state, context):
        if context.game_type != "werewolf":
            return super().choose_action(state, context)
        self._remember(state)
        choice = _discrete_choice(state.legal_actions)
        # Both choices come from the model for this exact decision. IDs are
        # validated against the server menu, including any model-selected backup.
        by_id = {action.action_id: action for action in state.legal_actions}
        def build(answer):
            if not isinstance(answer, dict):
                raise InvalidChoice("Return an object with your action choices.")
            for field in ("action_id", "backup_action_id"):
                value = answer.get(field)
                if type(value) in (str, int):
                    action = by_id.get(str(value).strip())
                    if action is not None:
                        return action
            raise InvalidChoice("Choose an action ID from the current legal menu.")

        choice = replace(choice, build=build, schema=object_schema({
            "action_id": {"type": "string", "enum": list(by_id)},
            "backup_action_id": {"type": "string", "enum": list(by_id)},
        }, reasoning=False), prompt={
            **choice.prompt,
            "instructions": "Select your preferred legal action and a backup from the same "
                            "menu. You may repeat your preferred ID.",
        })
        move, _ = self._ask(choice, state, context, counter="decision_calls")
        if move is None:
            # A different response format can recover a persistent action-ID error.
            labels = {f"Option {i}": action for i, action in enumerate(state.legal_actions, 1)}
            def select_option(answer):
                key = answer.get("option") if isinstance(answer, dict) else None
                if not isinstance(key, str) or key not in labels:
                    raise InvalidChoice("Return one of the listed option keys.")
                return labels[key]

            recovery = replace(choice, build=select_option, schema=object_schema({
                "option": {"type": "string", "enum": list(labels)},
            }, reasoning=False), prompt={
                "instructions": "Select one option key from this menu for your current move.",
                "menu": {key: {"id": action.action_id, "label": action.label}
                         for key, action in labels.items()},
            })
            move, _ = self._ask(recovery, state, context, counter="decision_calls")
        if move is None:
            raise RuntimeError("No legal model-selected move after action and recovery attempts.")
        game = state.raw.get("game_state") or {}
        if game.get("phase") == "night_seer":
            turn = {"day_counter_at_selection": game.get("day"), "target_seat": move.action_id}
            self.seer_investigation_choices[state.state_version] = turn
        return move

    def choose_message(self, state, context):
        if context.game_type != "werewolf":
            return super().choose_message(state, context)
        self._remember(state)
        if self._round != state.state_version:
            self._round = state.state_version
            self.own_round_messages = []
            self._round_ended = False
            self.answered_nominators = set()
            self.challenged_vote_targets = set()
        if self._round_ended or len(self.own_round_messages) >= 5:
            return TERMINATE_MESSAGING
        base = _message_choice(state, requests_left=4 - len(self.own_round_messages))

        day = (state.raw.get("game_state") or {}).get("day")
        new_public_statements = [
            row for row in self.public_history[self.history_at_last_reply:]
            if row["speaker"] != context.seat_position and row["day"] == day
        ]
        available_challenges = self.challenged_vote_targets | {context.seat_position}
        nominations_against_you = [
            row for row in new_public_statements
            if any(int(target) == context.seat_position
                   for target in PUBLIC_NOMINATION.findall(row["text"]))
        ]
        observation = getattr(state, "observation", "") or state.raw.get("observation") or ""
        is_villager = bool(VILLAGER_ROLE.search(observation))
        nomination_to_answer = next((
            row for row in reversed(nominations_against_you)
            if row["speaker"] not in self.answered_nominators
        ), None)
        answer_nomination = nomination_to_answer is not None and (
            is_villager or not self.answered_nominators
        )
        unsupported_vote = None
        if is_villager and not answer_nomination:
            for row in reversed(new_public_statements):
                statement = row["text"]
                silence_vote = SILENCE_VOTE.search(statement)
                if silence_vote:
                    accused = int(silence_vote[1])
                    target = int(silence_vote[2]) if silence_vote[2] else accused
                    if target == accused and target not in available_challenges | {row["speaker"]}:
                        unsupported_vote = {**row, "target": target, "reason": "silence"}
                        break
                for vote in PUBLIC_NOMINATION.finditer(statement):
                    target = int(vote[1])
                    if target in available_challenges | {row["speaker"]}:
                        continue
                    if (NO_EVIDENCE_BEFORE_VOTE.search(statement[:vote.start()])
                            or RANDOM_VOTE_REASON.match(statement[vote.end():])):
                        unsupported_vote = {**row, "target": target}
                        break
                if unsupported_vote is not None:
                    break

        opening_mentions = []
        if is_villager and not self.own_round_messages:
            own_seat = re.compile(rf"\bPlayer\s*{context.seat_position}\b", re.IGNORECASE)
            opening_mentions = [
                row for row in new_public_statements if own_seat.search(row["text"])
            ]

        required_reply = None
        if answer_nomination:
            required_reply = (
                "Address the selected nominator and their specific reason. Briefly "
                "correct what they misread in the discussion, or ask them for the "
                "specific behavior that supports the vote. Decide whether any role claim helps."
            )
        elif unsupported_vote is not None:
            required_reply = (
                "Address the player who announced the random or unsupported vote. "
                "Ask what specific behavior supports that target, or give a concrete "
                "reason to reconsider. For an accusation based on silence, check "
                "whether the target had spoken and whether others spoke as little. "
                "Ask what made this player stand out. Treat the target's role as unknown."
            )
        elif is_villager and not self.own_round_messages and (
            opening_mentions or len({row["speaker"] for row in new_public_statements}) >= 3
        ):
            required_reply = (
                "Make your first contribution now. If someone hints that you acted oddly, "
                "ask them to name the behavior. If a player shares a check but leaves out "
                "the target, ask which player they checked. Otherwise make one observation "
                "from the public chat or ask one named player a question tied to "
                "something they said. If there is no concrete suspect, ask what would "
                "change that player's vote. Avoid general invitations for more observations."
            )

        if is_villager and not new_public_statements:
            return WAIT
        word_limit = VILLAGER_MESSAGE_WORD_LIMIT if is_villager else MESSAGE_WORD_LIMIT
        decisions = ["send", "wait"] if is_villager else ["send", "wait", "end"]
        if required_reply:
            decisions = ["send"]

        def build(answer):
            if answer.get("decision") not in decisions:
                instruction = f"Send a brief public reply. {required_reply}" if required_reply else (
                    "Choose send or wait."
                )
                raise InvalidChoice(instruction)
            if answer.get("decision") == "wait":
                return WAIT
            if answer.get("recipient") is not None:
                raise InvalidChoice("Use public chat.")
            if answer.get("decision") == "send":
                words = str(answer.get("message") or "").split()
                if len(words) > word_limit or len(" ".join(words)) > MESSAGE_CHAR_LIMIT:
                    raise InvalidChoice("Rewrite your message more briefly and finish the thought.")
            return base.build(answer)

        choice = replace(base, build=build, schema=object_schema({
            **base.schema["properties"],
            "decision": {"type": "string", "enum": decisions},
            "recipient": {"type": "null"},
        }, reasoning=False), prompt={
            **base.prompt,
            "new_public_statements_since_your_last_reply": new_public_statements,
            "possible_public_nominations_against_you": nominations_against_you,
            "nomination_to_answer": nomination_to_answer if answer_nomination else None,
            "unsupported_vote_to_address": unsupported_vote,
            "early_mentions_of_your_seat": opening_mentions,
            "your_messages_already_selected_this_round": list(self.own_round_messages),
            "remaining_public_messages_including_this_one": 5 - len(self.own_round_messages),
            "instructions": (
                (
                    f"Send a short public reply now. {required_reply} "
                    if required_reply else
                    "Choose send or wait. Wait keeps you available for new chat. "
                    if is_villager else
                    "Choose send, wait, or end. Wait keeps you available for new chat. "
                    "End closes discussion. For wait or end, leave the message empty. "
                ) +
                "As a Villager, participate early and then prefer waiting when the only "
                "development repeats a question that has already been asked. Follow up "
                "on a new claim, a direct question, a concrete contradiction, or a "
                "meaningful vote shift. If someone justifies a vote by saying who "
                "another player targeted, verify the two seats against the transcript. "
                "If the seats were mixed up, name the actual target and ask whether "
                "that changes the vote. Cite one specific public fact and keep any "
                "inference provisional. Use one concise sentence or two short ones. "
                "Look for something that could change a ballot: a new nomination, a "
                "check, a factual discrepancy, or a question addressed to you. If a "
                "speaker singles someone out, compare the stated reason with what other "
                "players actually did. A placeholder vote can be questioned on its merits. "
                "Read your own last reply. With no intervening speaker, consider saving "
                "the turn unless you have an important correction, private result to "
                "disclose, or time-sensitive point you have not yet made. "
                "Choose for yourself. If speaking, use your own plain words and focus "
                "on one specific point the table can answer or act on. "
                f"If sending, write a complete thought within {word_limit} words and "
                f"{MESSAGE_CHAR_LIMIT} characters."
            ),
        })
        latest = self.public_history[-1]["sequence"] if self.public_history else None
        self._log(f"[discussion] day={day} seat={context.seat_position} "
                  f"latest_public_sequence={latest} asking model")
        reply, _ = self._ask(choice, state, context, counter="message_calls")
        if reply is None:
            self._log("[llm] No valid discussion decision after retries; waiting.")
            return WAIT
        if reply is WAIT:
            self._log("[discussion] model chose WAIT")
        elif reply is TERMINATE_MESSAGING:
            self._log("[discussion] model chose END")
            self._round_ended = True
        elif reply is not WAIT:
            self.history_at_last_reply = len(self.public_history)
            self.own_round_messages.append(reply.content)
            if answer_nomination:
                self.answered_nominators.add(nomination_to_answer["speaker"])
            elif unsupported_vote is not None:
                self.challenged_vote_targets.add(unsupported_vote["target"])
            self._log(f"[llm] public message: {reply.content}")
        return reply


def create_agent():
    load_dotenv()
    return WerewolfAgent(provider_from_env(), STRATEGY_FILE.read_text(encoding="utf-8"))
