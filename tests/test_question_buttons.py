"""Question and tool-permission buttons, through the exported Telegram sender.

A fake terminal stands in for the Grok TUI and a fake Bot API for Telegram. No
credentials, no network, no real terminal.
"""
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from test_public_export import load_bridge

QUESTION_KEYS = "Tab:next answer  |  Esc:scrollback  |  Shift+x:dismiss"
PERMIT_KEYS = "1/5:select  |  Tab:next option  |  Ctrl+c:cancel"


def card(rows, keys):
    head = "   Waiting for answers: 1 question                         8.7s [stop]"
    return "\n".join(["", head, ""] + ["  \u2503" + row for row in rows] + ["", "  " + keys, ""])


def question(title="Favorite color?", labels=("Red", "Blue")):
    rows = ["", "  " + title, "", ""]
    rows += ["  %d (\u25cb) %s" % (number, label) for number, label in enumerate(labels, 1)]
    rows += ["  z (\u25cb) Type your answer here", "", "  \u2191/\u2193 navigate \u00b7 y copy          Enter:select", ""]
    return card(rows, QUESTION_KEYS)


PERMIT = card([
    "",
    "  \u203a  Remove notes.txt file",
    "  \u2502 rm notes.txt",
    "  e edit pattern",
    "",
    "  1 (\u25cb) Always allow: rm notes.txt",
    "  3 (\u25cf) Yes, proceed",
    "  4 (\u25cb) No, reject (type to add feedback)",
    "  5 (\u25cb) Never allow: rm notes.txt",
    "    (\u25cb) Yes, and don't ask again for anything (always-approve mode)",
    "",
], PERMIT_KEYS)


# A long command in a small (80x24) window: the title row is not on the screen.
CUT_PERMIT = card([
    "  \u2502 python3 -c\u00b7",
    "  \u2506 \"import json; print(json.dumps({'a': 1}))\"",
    "  \u2026 Ctrl+F to expand",
    "  1 (\u25cb) Always allow: python3 -c \"import json; print(js\u2026",
    "  3 (\u25cf) Yes, proceed",
    "  4 (\u25cb) No, reject (type to add feedback)",
    "  5 (\u25cb) Never allow: python3 -c",
    "    (\u25cb) Yes, and don't ask again for anything (always-approve mode)",
], PERMIT_KEYS)


class QuestionButtonsTest(unittest.TestCase):
    env = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bridge = load_bridge('public_question_buttons', GRB_STATE_DIR=self.tmp.name, GRB_CHAT_LANE='tui',
                                  GRB_LANGUAGE='en', **self.env)
        self.screen = ''
        self.in_mode = '0'  # tmux's #{pane_in_mode}; '1' is a scrolled (copy-mode) window
        self.keys = []
        self.writes = []
        self.sent = []
        self.toasts = []
        self.next_id = 10
        for name, fake in (('_tmux', self.tmux), ('tg', self.tg)):
            patcher = mock.patch.object(self.bridge, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(self.bridge, 'tui_session_id', return_value='session')
        patcher.start()
        self.addCleanup(patcher.stop)

    def tmux(self, *args, input_text=None):
        if args[0] == 'send-keys':
            self.keys.append(args[-1])
        if args[0] in ('send-keys', 'load-buffer', 'paste-buffer'):
            self.writes.append(args[0])
        if args[0] == 'display-message':
            return SimpleNamespace(returncode=0, stdout=self.in_mode + '\n', stderr='')
        return SimpleNamespace(returncode=0, stdout=self.screen, stderr='')

    def tg(self, method, timeout=60, **params):
        if method == 'sendMessage':
            self.next_id += 1
            self.sent.append(params)
            return {'ok': True, 'result': {'message_id': self.next_id}}
        if method == 'answerCallbackQuery':
            self.toasts.append(params.get('text', ''))
        return {'ok': True, 'result': True}

    def show(self, screen):
        self.screen = screen
        self.bridge.question_buttons_tick()
        self.bridge.question_buttons_tick()

    def buttons(self):
        markup = json.loads(self.sent[-1]['reply_markup'])
        return [button for row in markup['inline_keyboard'] for button in row]

    def press(self, button, chat=None):
        chat = self.bridge.CHAT_ID if chat is None else chat
        self.bridge.handle_telegram_callback({
            'id': 'q', 'data': button['callback_data'], 'from': {'id': chat},
            'message': {'message_id': self.next_id, 'chat': {'id': chat}}})
        return self.toasts[-1]

    def test_question_goes_out_once_with_a_button_per_choice(self):
        self.show(question())
        self.bridge.question_buttons_tick()
        self.assertEqual(len(self.sent), 1)
        self.assertIn('Favorite color?', self.sent[0]['text'])
        self.assertEqual([button['text'] for button in self.buttons()], ['1. Red', '2. Blue'])

    def test_pressed_button_types_that_answer(self):
        self.show(question())
        toast = self.press(self.buttons()[1])
        self.assertEqual(self.keys, ['2'])
        self.assertIn('2. Blue', toast)

    def test_button_of_a_replaced_question_types_nothing(self):
        self.show(question())
        old = self.buttons()[0]
        self.screen = question('Size?', ('Small', 'Large'))
        toast = self.press(old)
        self.assertEqual(self.keys, [])
        self.assertIn('already passed', toast)

    def test_permission_offers_allow_once_and_deny_only(self):
        self.show(PERMIT)
        self.assertIn('rm notes.txt', self.sent[0]['text'])
        self.assertEqual([button['text'] for button in self.buttons()], ['Allow once', 'Deny'])
        self.press(self.buttons()[0])
        self.assertEqual(self.keys, ['3'])

    def test_long_command_without_its_title_offers_deny_only(self):
        self.show(CUT_PERMIT)
        self.assertIn('import json', self.sent[0]['text'])
        self.assertIn('only Deny is here', self.sent[0]['text'])
        self.assertEqual([button['text'] for button in self.buttons()], ['Deny'])
        self.press(self.buttons()[0])
        self.assertEqual(self.keys, ['4'])

    def test_answer_that_quotes_a_card_is_not_a_card(self):
        quoted = CUT_PERMIT.replace(PERMIT_KEYS, 'Shift+Tab:mode  |  Ctrl+x:shortcuts')
        self.show(quoted)
        self.assertEqual(self.sent, [])

    def test_another_chat_cannot_press(self):
        self.show(PERMIT)
        self.press(self.buttons()[0], chat='999')
        self.assertEqual(self.keys, [])

    def test_scrolled_window_types_nothing_and_keeps_the_button(self):
        self.show(PERMIT)
        deny = self.buttons()[1]
        self.in_mode = '1'
        toast = self.press(deny)
        self.assertEqual(self.keys, [])
        self.assertIn('scrolled up', toast)
        self.in_mode = '0'
        toast = self.press(deny)
        self.assertEqual(self.keys, ['4'])
        self.assertIn('Entered', toast)

    def test_text_sent_while_a_card_is_up_is_not_typed_into_it(self):
        self.bridge._TUI_JOB_ACTIVE.set()
        self.addCleanup(self.bridge._TUI_JOB_ACTIVE.clear)
        for screen in (PERMIT, CUT_PERMIT, question()):
            self.screen = screen
            self.assertIs(self.bridge.maybe_busy_inject_telegram('no, do not do that', 'telegram'), False)
        self.assertEqual(self.writes, [])


class QuestionButtonsOffTest(QuestionButtonsTest):
    env = {'GRB_QUESTION_BUTTONS': '0'}

    def test_question_goes_out_once_with_a_button_per_choice(self):
        self.show(question())
        self.show(PERMIT)
        self.assertEqual(self.sent, [])

    test_pressed_button_types_that_answer = None
    test_button_of_a_replaced_question_types_nothing = None
    test_permission_offers_allow_once_and_deny_only = None
    test_long_command_without_its_title_offers_deny_only = None
    test_another_chat_cannot_press = None
    test_scrolled_window_types_nothing_and_keeps_the_button = None


if __name__ == '__main__':
    unittest.main()
