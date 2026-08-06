import logging
import os

import httpx

NTFY_URL = os.environ.get('NTFY_URL', 'http://ntfy:80')
NTFY_TOPIC = os.environ.get('NTFY_TOPIC', 'maestro-approvals')
DASHBOARD_URL = os.environ.get('DASHBOARD_URL', 'https://dashboard.crobinson.xyz')

log = logging.getLogger(__name__)


async def push_yellow(agent_name: str, action: str, run_id: int) -> None:
    await _post(
        content=f'Maestro: {agent_name} proposes {action}. Tap to approve or reject.',
        headers={
            'Title': 'Maestro: Approval needed',
            'Priority': '4',
            'Tags': 'warning',
            'Actions': f'view, Open dashboard, {DASHBOARD_URL}/approvals/{run_id}',
        },
    )


async def push_red(agent_name: str, reason: str) -> None:
    await _post(
        content=f'🚨 Maestro STOPPED: {agent_name} hit RED zone. {reason}. Manual sign-off required.',
        headers={
            'Title': f'BLOCKED: {agent_name}',
            'Priority': '5',
            'Tags': 'rotating_light',
        },
    )


async def _post(content: str, headers: dict) -> None:
    try:
        async with httpx.AsyncClient() as client:
            await client.post(
                f'{NTFY_URL}/{NTFY_TOPIC}',
                content=content,
                headers=headers,
                timeout=5,
            )
    except Exception as e:
        log.warning(f'ntfy push failed: {e}')
