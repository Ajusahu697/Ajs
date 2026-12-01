from .client import YonoPanelClient
from config import YONOPANEL_BASE_URL, YONOPANEL_API_KEY

yonopanel_client = YonoPanelClient(YONOPANEL_BASE_URL, YONOPANEL_API_KEY)
