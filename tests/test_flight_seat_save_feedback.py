import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


class FlightSeatSaveFeedbackTests(unittest.TestCase):
    def test_save_redirect_carries_confirmation_in_url(self):
        app = (ROOT / "app.py").read_text()
        self.assertIn(
            "url_for('edit_flight_seat', flight_id=flight_id, saved=1)", app
        )
        self.assertIn("saved=request.args.get('saved') == '1'", app)

    def test_template_shows_prominent_saved_banner(self):
        template = (ROOT / "templates" / "flight_seat.html").read_text()
        self.assertIn("seat-banner-success", template)
        self.assertIn("✓ Seat details saved", template)
        self.assertIn("Saving…", template)


if __name__ == "__main__":
    unittest.main()
