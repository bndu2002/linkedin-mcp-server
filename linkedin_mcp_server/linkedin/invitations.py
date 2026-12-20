"""Sent-invitations page reader (ground-truth reconciliation source).

Reads LinkedIn's own "Sent invitations" ledger (My Network → Manage
invitations → Sent) and returns every pending outgoing invitation as a
structured card. Downstream reconciliation diffs this list against what the
caller *believes* it has sent, so the contract is deliberately fail-closed:

- A page that shows invitation cards → status "ok" with the cards.
- A page that affirmatively says there are no pending invitations →
  status "empty" with zero cards.
- Anything else (layout change, interstitial, wrong page) → status
  "unrecognized_page". Zero cards WITHOUT an explicit empty state is never
  reported as "no invitations" — a scrape failure must not read as
  "LinkedIn shows nothing sent" (that misread is how silent queue drains
  stay invisible).

Card detection is anchored on the Withdraw control, present on every sent
invitation across both the classic list and SDUI rewrites, rather than on
list/item class names. The en-US aria-label "Withdraw invitation sent to
<name>" doubles as a name source when a card's profile anchor is missing.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession

logger = logging.getLogger(__name__)

SENT_INVITATIONS_URL = "https://www.linkedin.com/mynetwork/invitation-manager/sent/"

# Rounds of load-more work. SDUI lists ignore window.scrollTo and append the
# next batch only on real wheel input (same finding as SectionCapture's
# _wheel_load), so each round wheels at the viewport centre and re-parses.
# Rounds only continue while the card count grows (two stale rounds end the
# read), so short lists stop almost immediately; the cap bounds worst-case
# page work on long lists (~15 cards/screen × 30 rounds ≫ any realistic
# pending-invitations backlog).
_MAX_LOAD_ROUNDS = 30
_WHEEL_DELTA = 1200
_STALE_ROUNDS_TO_STOP = 2

# Explicit empty-state phrasings (en-US; the browser locale is forced to
# en-US by BrowserManager). Checked against the main content's innerText.
_EMPTY_STATE_RE = re.compile(
    r"no pending invitations|no sent invitations|you haven'?t sent any invitations",
    re.IGNORECASE,
)

# The page is "recognized" when its text talks about sent invitations at all —
# used only to split zero-card results into "empty" vs "unrecognized_page".
_PAGE_SIGNATURE_RE = re.compile(r"invitation", re.IGNORECASE)

# Bare function expression — run_on_linkedin wraps it as ({script})(arg),
# so an IIFE here would be called twice.
_SENT_CARDS_JS = r"""() => {
  const main = document.querySelector('main') || document.body;
  const results = [];
  const seen = new Set();
  const debug = [];

  // Withdraw controls, found by their visible text LEAF rather than by
  // element kind: SDUI variants render the control without button tags or
  // roles (verified live 2026-12-20: 21 cards, zero <button>/[role=button]
  // matches). A leaf whose entire text is "Withdraw" is the control's label
  // wherever it sits in the tree.
  const leafs = [];
  for (const el of main.querySelectorAll('*')) {
    if (el.childElementCount === 0 && /^withdraw$/i.test((el.textContent || '').trim())) {
      leafs.push(el);
    }
  }

  for (const leaf of leafs) {
    // Prefer a real interactive ancestor when one exists (classic DOM).
    const interactive = leaf.closest('button, a, [role="button"]');
    const control = interactive || leaf;
    const aria = (control.getAttribute('aria-label') || '').trim();

    // The card: nearest ancestor that carries a profile anchor, or failing
    // that, one whose text looks like a whole invitation card ("Sent X ago").
    let anchor = null;
    let card = null;
    let node = control.parentElement;
    for (let depth = 0; node && node !== main && depth < 12; depth += 1) {
      if (!anchor) {
        const a = node.querySelector('a[href*="/in/"]');
        if (a) { anchor = a; card = node; break; }
      }
      if (!card && /\bSent\b[\s\S]*\bago\b/i.test(node.innerText || '')) {
        card = node;
        // keep climbing a little for an anchor
      }
      node = node.parentElement;
    }
    if (!card) card = control.parentElement;

    let profilePath = null;
    if (anchor) {
      const m = (anchor.getAttribute('href') || '').match(/\/in\/([^/?#]+)/);
      if (m) profilePath = '/in/' + decodeURIComponent(m[1]) + '/';
    }

    // Name: aria-label suffix first, then anchor text, then the card's first
    // non-empty text line (the live variant renders "Name / headline /
    // Sent X ago / Withdraw").
    let name = null;
    const ariaMatch = aria.match(/^withdraw invitation sent to\s+(.+)$/i);
    if (ariaMatch) {
      name = ariaMatch[1].trim();
    } else if (anchor) {
      const line = (anchor.innerText || '')
        .split('\n').map((s) => s.trim()).find((s) => s.length > 0);
      if (line) name = line;
    }
    if (!name && card) {
      const line = (card.innerText || '')
        .split('\n').map((s) => s.trim())
        .find((s) => s.length > 0 && !/^withdraw$/i.test(s));
      if (line) name = line;
    }

    if (debug.length < 3) {
      const chain = [];
      let p = leaf;
      for (let d = 0; p && d < 6; d += 1) { chain.push(p.tagName); p = p.parentElement; }
      debug.push({
        chain: chain.join('>'),
        cardTextHead: card ? (card.innerText || '').slice(0, 120) : null,
        hasAnchor: Boolean(anchor),
      });
    }

    if (!name && !profilePath) continue;
    const key = (profilePath || '') + '|' + (name || '');
    if (seen.has(key)) continue;
    seen.add(key);
    results.push({ name, profilePath, withdrawLabel: aria || null });
  }

  const mainText = main.innerText || '';
  // Advertised count: the "People N" chip on the live variant; absent on
  // older layouts, so null is fine.
  const countMatch = mainText.match(/People\s+(\d+)/i);

  return {
    finalUrl: window.location.href,
    cards: results,
    withdrawControlCount: leafs.length,
    textHasWithdraw: /\bwithdraw\b/i.test(mainText),
    advertisedCount: countMatch ? Number(countMatch[1]) : null,
    mainTextHead: mainText.slice(0, 400),
    debug,
  };
}"""


class SentInvitationsReader:
    """Read the sent-invitations ledger into structured cards."""

    def __init__(
        self,
        session: PageSession,
        navigator: PageNavigator,
        content: PageContentReader,
    ):
        self._session = session
        self._navigator = navigator
        self._content = content

    async def get_sent_invitations(self) -> dict[str, Any]:
        """Navigate to the Sent invitations page and list every pending invite.

        Returns:
            {
              url, status: "ok" | "empty" | "unrecognized_page",
              invitations: [{name, profile_path, withdraw_label}],
              withdraw_control_count, page_text_head
            }
        """
        await self._navigator._navigate_to_page(SENT_INVITATIONS_URL)
        await self._session.check_rate_limit()
        try:
            await self._session.page.wait_for_selector("main", timeout=5000)
        except PlaywrightTimeoutError:
            logger.debug("No <main> element on %s", SENT_INVITATIONS_URL)
        await self._session.dismiss_modal()

        # Load the whole list: wheel until the card count stops growing, with
        # a one-shot "Show more" pager click as fallback when wheeling stalls.
        page = self._session.page
        viewport = page.viewport_size or {"width": 1280, "height": 720}
        await page.mouse.move(viewport["width"] // 2, viewport["height"] // 2)

        data: dict[str, Any] = await self._session.run_on_linkedin(_SENT_CARDS_JS)
        stale = 0
        pager_tried = False
        for _ in range(_MAX_LOAD_ROUNDS):
            await page.mouse.wheel(0, _WHEEL_DELTA)
            await self._session.delay(1.0)
            new_data: dict[str, Any] = await self._session.run_on_linkedin(
                _SENT_CARDS_JS
            )
            grew = len(new_data.get("cards", [])) > len(data.get("cards", []))
            data = new_data
            if grew:
                stale = 0
                continue
            stale += 1
            if stale < _STALE_ROUNDS_TO_STOP:
                continue
            if not pager_tried:
                pager_tried = True
                clicked = False
                for label in ("Show more results", "Show more", "Load more"):
                    try:
                        if await self._content.click_button_by_text(
                            label, scope="main", timeout=1000
                        ):
                            clicked = True
                            break
                    except Exception:  # pager is optional; absence is normal
                        break
                if clicked:
                    await self._session.delay(1.0)
                    stale = 0
                    continue
            break

        cards = [
            {
                "name": c.get("name"),
                "profile_path": c.get("profilePath"),
                "withdraw_label": c.get("withdrawLabel"),
            }
            for c in data.get("cards", [])
        ]
        text_head: str = data.get("mainTextHead") or ""

        text_has_withdraw = bool(data.get("textHasWithdraw"))
        if cards:
            status = "ok"
        elif _EMPTY_STATE_RE.search(text_head) or (
            # A recognized invitations page whose text shows NO Withdraw
            # control anywhere is an empty ledger even if the exact
            # empty-state copy changed. If the text DOES say Withdraw but
            # zero cards parsed, that's a scrape failure — fail closed.
            _PAGE_SIGNATURE_RE.search(text_head)
            and not text_has_withdraw
        ):
            status = "empty"
        else:
            status = "unrecognized_page"
            logger.warning(
                "sent invitations: unrecognized page at %s "
                "(withdraw leafs: %s, text has withdraw: %s)",
                data.get("finalUrl"),
                data.get("withdrawControlCount"),
                text_has_withdraw,
            )

        advertised = data.get("advertisedCount")
        return {
            "url": data.get("finalUrl") or SENT_INVITATIONS_URL,
            "status": status,
            "invitations": cards,
            "withdraw_control_count": int(data.get("withdrawControlCount") or 0),
            "advertised_count": int(advertised) if advertised is not None else None,
            "page_text_head": text_head,
            "debug": data.get("debug") or [],
        }
