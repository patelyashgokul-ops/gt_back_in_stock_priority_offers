"""Privacy for the supported native hosted gateway; no custom payment protocol."""
import logging


class _CallbackPrivacy(logging.Filter):
    def filter(self, record):
        if 'with data' in str(record.msg):
            record.msg = 'Buckaroo callback received; provider payload omitted.'
            record.args = ()
        return True


_logger = logging.getLogger('odoo.addons.payment_buckaroo.controllers.main')
if not any(isinstance(item, _CallbackPrivacy) for item in _logger.filters):
    _logger.addFilter(_CallbackPrivacy())
