"""Offline regression checks for explicit exit and noisy mail alerts."""
import sys
from unittest import mock

from mailbrief.features import notify
from mailbrief.features.alerts import next_mail_alert
from tests.test_mailbrief import Isolated


class NotificationPreferences(Isolated):
    def test_full_exit_blocks_all_toasts_including_vip_and_reminders(self):
        notify.stop_until_opened()
        with mock.patch.object(notify, 'is_holy_time') as holy, mock.patch.object(notify, '_show') as show:
            self.assertFalse(notify.toast('urgent', [], vip=True))
            self.assertFalse(notify.toast('manual', [], kind='reminder'))
            holy.assert_not_called()
            show.assert_not_called()
        notify.resume_on_open()
        with mock.patch.object(notify, 'is_holy_time', return_value=False), \
                mock.patch.object(notify, 'paused_until', return_value=None), \
                mock.patch.object(notify, '_show') as show:
            self.assertTrue(notify.toast('urgent', [], vip=True))
            show.assert_called_once()

    def test_exit_during_toast_preparation_prevents_submission(self):
        with mock.patch.object(notify, 'is_holy_time', return_value=False), \
                mock.patch.object(notify, 'paused_until', return_value=None), \
                mock.patch.object(notify, 'sound_mode', side_effect=lambda: notify.stop_until_opened() or 'off'), \
                mock.patch.object(notify, '_show') as show:
            self.assertEqual(notify.toast_status('mail', []), 'stopped')
            show.assert_not_called()

    def test_scheduled_check_and_signin_do_not_unmute_but_manual_open_does(self):
        from mailbrief import cli
        notify.stop_until_opened()
        with mock.patch('mailbrief.features.diag.setup_logging'), mock.patch.object(cli, 'paused_until', return_value=None), \
                mock.patch.object(cli, 'is_holy_time', return_value=False), mock.patch.object(cli, 'serve') as serve, \
                mock.patch.object(cli, 'check_alerts') as check, mock.patch.object(cli, 'fire_reminders'):
            with mock.patch.object(sys, 'argv', ['MailBrief.exe', '--check']):
                cli.main()
            check.assert_called_once()
            self.assertTrue(notify.stopped_on_exit())
            with mock.patch.object(sys, 'argv', ['MailBrief.exe', '--today']):
                cli.main()
            serve.assert_not_called()
            self.assertTrue(notify.stopped_on_exit())
            with mock.patch.object(sys, 'argv', ['MailBrief.exe']):
                cli.main()
            self.assertFalse(notify.stopped_on_exit())
            serve.assert_called_once_with('')

    def test_one_mail_one_alert_and_optional_categories_are_quiet(self):
        reasons = [('urgent', 'urgent', True), ('rule', 'custom', True), ('invite', 'invite', True)]
        seen = set()
        self.assertEqual(next_mail_alert(reasons, 'm', seen, False, False), 'urgent')
        self.assertIsNone(next_mail_alert(reasons, 'm', seen, False, False))
        self.assertEqual(len(seen), 3)
        for kind in ('invite', 'waiting', 'vendor'):
            optional = [(kind, 'optional', True)]
            self.assertIsNone(next_mail_alert(optional, 'm', set(), False, False))
            self.assertEqual(next_mail_alert(optional, 'm', set(), True, False), 'optional')
            self.assertEqual(next_mail_alert(optional, 'm', set(), False, True), 'optional')
        self.assertEqual(next_mail_alert([('rule', 'custom', True)], 'm', set(), False, False), 'custom')

    def test_settings_save_alert_level_and_reject_unknown_values(self):
        from mailbrief.web.server import Handler
        from mailbrief import config, storage
        Handler.post_reminder_prefs(None, {'mail_alert_level': 'all'})
        Handler.post_reminder_prefs(None, {'mail_alert_level': 'unknown'})
        self.assertEqual(storage.load_json(config.SETTINGS_FILE, {})['mail_alert_level'], 'all')

    def test_ui_exit_mutes_but_installer_shutdown_does_not(self):
        from mailbrief.web import server
        handler = mock.Mock()
        with mock.patch.object(server, 'close_tray'), mock.patch.object(server.window, 'quit_app'):
            server.Handler.post_quit(handler, {'t': 'updater'})
            self.assertFalse(notify.stopped_on_exit())
            server.Handler.post_quit(handler, {'stop_notifications': '1'})
            self.assertTrue(notify.stopped_on_exit())
            self.assertIn('ההתראות יישארו שקטות', handler._send.call_args.args[0])
