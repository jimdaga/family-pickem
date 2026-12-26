from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.template import loader
from django.core.validators import validate_email
from django.core.exceptions import FieldError, ValidationError as DjangoValidationError
from django.contrib.auth.models import User
from django.contrib.auth import get_user_model
from django import forms
from pickem_api.models import GamePicks
from pickem_api.models import GamesAndScores, GameWeeks, Teams, userSeasonPoints, userStats, UserProfile, Notification
from .forms import (
    ChooseUsernameForm,
    CreateFamilyForm,
    FamilyInviteCreateForm,
    FamilyAdminSettingsForm,
    FamilyBannerForm,
    FamilyPublicationForm,
    FamilyManualPickForm,
    FamilyWeekWinnerForm,
    FamilyMembershipUpdateForm,
    GamePicksForm,
    JoinFamilyForm,
    MessageBoardPostForm,
    MessageBoardCommentForm,
    PickSubmissionForm,
    QuickCommentForm,
)
from .models import FamilyPublication, MessageBoardPost, MessageBoardComment, MessageBoardVote, SiteBanner

from django.shortcuts import render, get_object_or_404, redirect
from django.db import IntegrityError, transaction
from django.db.models import Sum, Count, F, Q, Avg
from django.db.models.functions import Coalesce
from django.contrib.auth.decorators import login_required
from django.urls import reverse
from django.utils.text import slugify
from django.views.decorators.http import require_http_methods
from django.contrib import messages
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from functools import wraps
from urllib.parse import parse_qs, urlparse
from collections import defaultdict
import hashlib
import json
import logging
import secrets

from datetime import date, timedelta

from django.forms import formset_factory
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from pickem.utils import get_season as get_season_from_api
from pickem_api.authz import (
    ROLE_ORDER,
    AuthenticationRequired,
    PermissionDeniedForTenant,
    TenantNotFound,
    get_real_user_family_memberships,
    get_user_family_memberships,
    require_tenant_context,
    role_allows,
)
from pickem_api.models import (
    Family, FamilyAuditLog, FamilyInvitation, FamilyMembership, Pool,
    PoolMemberPayment, PoolSettings,
)
from pickem_api.logo_processing import LogoValidationError, process_family_logo
from pickem_homepage.sparkline import (
    SPARKLINE_HEIGHT, SPARKLINE_WIDTH, sparkline_area, sparkline_average,
    sparkline_end_point, sparkline_points, sparkline_ticks,
)
from pickem_homepage.authz import family_member_required
from pickem_homepage.emailing import (
    resend_invite_email_is_configured,
    send_family_invitation_email,
)

ESPN_NEWS_URL = 'https://site.api.espn.com/apis/site/v2/sports/football/nfl/news'
logger = logging.getLogger(__name__)


def _delete_obsolete_family_logo(storage, family_id, logo_name):
    """Best-effort cleanup for an already-committed, server-generated logo."""
    try:
        storage.delete(logo_name)
    except Exception:
        # Keep the stable tenant/key correlation needed for operational cleanup,
        # without ever emitting an upload filename, signed URL, or credentials.
        logger.warning(
            "Family logo cleanup failed family_id=%s logo_key=%s",
            family_id,
            logo_name,
            exc_info=True,
        )


@require_http_methods(["GET", "POST"])
def account_signup_google_only(request):
    return render(request, 'account/signup.html', {'gameseason': get_season()})


def account_local_page_disabled(request):
    """allauth email/password pages: unused under Google-only sign-in."""
    return redirect('profile')


def account_inactive(request):
    return render(request, 'account/account_inactive.html', {'gameseason': get_season()})


def get_espn_nfl_news(limit=6):
    """Fetch recent NFL headlines from ESPN for the lobby news tiles.

    Cached for 15 minutes and fully fail-safe: any error (timeout, non-200,
    parse) returns an empty list so the lobby always renders.
    """
    import logging
    from django.core.cache import cache

    cache_key = f'espn_nfl_news_{limit}'
    # A cache backend outage must never take down the lobby, so treat cache
    # read/write failures as a miss rather than letting them propagate.
    try:
        cached = cache.get(cache_key)
    except Exception:
        cached = None
    if cached is not None:
        return cached

    articles = []
    try:
        import requests
        response = requests.get(
            ESPN_NEWS_URL,
            params={'limit': limit},
            headers={'Content-Type': 'application/json'},
            timeout=4,
        )
        response.raise_for_status()
        for item in (response.json().get('articles') or [])[:limit]:
            images = item.get('images') or []
            web = (item.get('links') or {}).get('web') or {}
            articles.append({
                'headline': item.get('headline', ''),
                'description': item.get('description', ''),
                'url': web.get('href', ''),
                'image': images[0].get('url') if images else '',
                'published': item.get('published', ''),
            })
    except Exception:
        logging.getLogger(__name__).warning('ESPN news fetch failed', exc_info=True)
        articles = []

    try:
        cache.set(cache_key, articles, 900)  # 15 minutes
    except Exception:
        logging.getLogger(__name__).warning('ESPN news cache write failed', exc_info=True)
    return articles


def get_season(display_name=False):
    return get_season_from_api(display_name=display_name)

def current_user_picks(picks, user):
    return picks.filter(Q(userID=str(user.id)) | Q(uid=user.id)).distinct()


def _coerce_json_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == 'true':
            return True
        if normalized == 'false':
            return False
    raise ValueError("invalid_setting_value")


def build_first_name_map(user_ids):
    """{userID: real first name} for identifying who is behind a username.

    Deliberately separate from build_user_display_maps so the PUBLIC global
    leaderboard, which uses that helper, can never pick real names up by
    accident. Only tenant pages (visible to fellow league members) call this.
    """
    from allauth.socialaccount.models import SocialAccount

    raw_ids = {str(uid) for uid in user_ids if uid}
    numeric_ids = {int(uid) for uid in raw_ids if uid.isdigit()}
    names = {}
    missing = []
    for uid, user in User.objects.in_bulk(numeric_ids).items():
        first = (user.first_name or '').strip()
        if first:
            names[str(uid)] = first
        else:
            missing.append(uid)

    # One batched query for accounts created before first_name was populated,
    # so a tooltip is never blank where real_first_name would have found a name.
    if missing:
        for account in SocialAccount.objects.filter(
            provider='google', user_id__in=missing
        ):
            given = ((account.extra_data or {}).get('given_name') or '').strip()
            if given:
                names[str(account.user_id)] = given
    return names


def build_user_display_maps(user_ids):
    """Return ({userID: display_name}, {userID: avatar_url}) with two queries.

    Batch replacement for the per-row safe_username / lookupavatar template
    filters, which issue one query per player per section on list pages
    (standings called them dozens of times per render). Keys are strings to
    match the userID CharFields on points models.
    """
    from allauth.socialaccount.models import SocialAccount

    raw_ids = {str(uid) for uid in user_ids if uid}
    numeric_ids = {int(uid) for uid in raw_ids if uid.isdigit()}
    users = User.objects.in_bulk(numeric_ids)
    social_accounts = {}
    for account in SocialAccount.objects.filter(user_id__in=numeric_ids):
        social_accounts.setdefault(account.user_id, account)

    # account.get_avatar_url() resolves its provider per instance, and each
    # resolution queries SocialApp -- one query per linked picker. Resolve each
    # provider once and wrap every account of that provider with it.
    providers = {}

    def avatar_for(account):
        provider = providers.get(account.provider)
        if provider is None:
            provider = providers[account.provider] = account.get_provider()
        return provider.wrap_account(account).get_avatar_url()

    usernames, avatars = {}, {}
    for key in raw_ids:
        user = users.get(int(key)) if key.isdigit() else None
        if user:
            usernames[key] = user.username or (
                user.email.split('@')[0] if user.email else f"User {key}"
            )
        elif key.isdigit():
            usernames[key] = "Unknown User"
        else:
            usernames[key] = f"User {key}"

        account = social_accounts.get(int(key)) if key.isdigit() else None
        if account:
            avatars[key] = avatar_for(account)
        elif user:
            email_hash = hashlib.md5((user.email or '').lower().encode('utf-8')).hexdigest()
            avatars[key] = f"https://www.gravatar.com/avatar/{email_hash}?d=identicon&s=64"
        else:
            avatars[key] = "https://www.gravatar.com/avatar/?d=identicon&s=64"
    return usernames, avatars


def build_user_profile_map(user_ids):
    """Tagline + favorite-team row for each user, in two queries total.

    Deliberately not the ``lookuplogo`` template filter: that issues a query
    per call, and the standings breakdown renders one per player. Returns an
    entry for every requested id, so the template never has to guard a miss.
    """
    raw_ids = {str(uid) for uid in user_ids if uid}
    if not raw_ids:
        return {}
    numeric_ids = {int(uid) for uid in raw_ids if uid.isdigit()}

    profiles = {
        str(p.user_id): p
        for p in UserProfile.objects.filter(user_id__in=numeric_ids)
    }
    slugs = {p.favorite_team for p in profiles.values() if p.favorite_team}
    teams = {
        t.teamNameSlug: t
        for t in Teams.objects.filter(teamNameSlug__in=slugs)
    } if slugs else {}

    result = {}
    for key in raw_ids:
        profile = profiles.get(key)
        result[key] = {
            'tagline': (profile.tagline or None) if profile else None,
            'team': teams.get(profile.favorite_team) if profile else None,
        }
    return result

def select_dashboard_snapshot_games(games, *, today=None):
    """The games the lobby should show. See select_dashboard_snapshot_day() for
    which day (if any) was selected -- callers that label the section need it,
    because Friday deliberately shows Thursday night's slate."""
    return select_dashboard_snapshot_day(games, today=today)[0]


def select_dashboard_snapshot_day(games, *, today=None):
    """Return ``(games, narrowed_to_date)``.

    ``narrowed_to_date`` is None when the whole week is shown, otherwise the
    date the snapshot narrowed to. It is NOT always today: on Friday the lobby
    shows Thursday night's game, so a heading built from this must name that
    day rather than claiming "today".
    """
    today = today or timezone.localdate()
    weekday = today.weekday()

    if weekday in (1, 2):
        return games, None

    if weekday == 4:
        target_date = today - timedelta(days=1)
    else:
        target_date = today

    day_games = games.filter(startTimestamp__date=target_date)
    if day_games.exists():
        return day_games, target_date
    return games, None

def attach_dashboard_pick_groups(games, *, pool, family, viewer=None):
    game_ids = [game.id for game in games]
    if not game_ids:
        return games

    active_user_ids = set(
        FamilyMembership.objects.filter(
            family=family,
            status=FamilyMembership.Status.ACTIVE,
            user__is_active=True,
        ).values_list('user_id', flat=True)
    )
    picks = GamePicks.objects.filter(
        pool=pool,
        pick_game_id__in=game_ids,
    ).order_by('pick_game_id', 'pick', 'uid', 'userID')

    # The viewer's own pick per game, so each card can show "You picked X" with a
    # correct/incorrect indicator once the game is scored. Keyed by game id.
    viewer_pick_by_game = {}
    if viewer is not None and getattr(viewer, 'is_authenticated', False):
        for game_id, pick_slug in current_user_picks(
            GamePicks.objects.filter(pool=pool, pick_game_id__in=game_ids), viewer
        ).values_list('pick_game_id', 'pick'):
            viewer_pick_by_game[game_id] = pick_slug

    pick_user_ids = set()
    for pick in picks:
        user_id = pick.uid
        if not user_id and str(pick.userID).isdigit():
            user_id = int(pick.userID)
        if user_id in active_user_ids:
            pick_user_ids.add(user_id)

    users = User.objects.in_bulk(pick_user_ids)
    picks_by_game_team = defaultdict(lambda: defaultdict(list))
    for pick in picks:
        user_id = pick.uid
        if not user_id and str(pick.userID).isdigit():
            user_id = int(pick.userID)
        user = users.get(user_id)
        if user:
            picks_by_game_team[pick.pick_game_id][pick.pick].append(user)

    for game in games:
        groups = []
        for team_slug, team_name in (
            (game.awayTeamSlug, game.awayTeamName),
            (game.homeTeamSlug, game.homeTeamName),
        ):
            users_for_team = sorted(
                picks_by_game_team[game.id].get(team_slug, []),
                key=lambda user: user.username.lower(),
            )
            if users_for_team:
                groups.append({
                    'team_slug': team_slug,
                    'team_name': team_name,
                    'users': users_for_team,
                })
        game.dashboard_pick_groups = groups

        # The viewer's own pick, resolved to a display name + correct/incorrect
        # state (None until the game is scored). Used for the card's "Your pick".
        viewer_slug = viewer_pick_by_game.get(game.id)
        if viewer_slug:
            if viewer_slug == game.homeTeamSlug:
                viewer_team_name = game.homeTeamName
            elif viewer_slug == game.awayTeamSlug:
                viewer_team_name = game.awayTeamName
            else:
                viewer_team_name = viewer_slug
            # 'pending' until the game is scored, then 'correct'/'incorrect'.
            viewer_status = 'pending'
            if game.gameScored and game.gameWinner:
                viewer_status = 'correct' if viewer_slug == game.gameWinner else 'incorrect'
            game.viewer_pick = {
                'team_slug': viewer_slug,
                'team_name': viewer_team_name,
                'status': viewer_status,
            }
        else:
            game.viewer_pick = None

    return games

def get_default_active_pool_for_family(family):
    """Return a family's default active pool, or first active pool as a safe fallback."""
    default_pool = (
        Pool.objects.filter(
            family=family,
            status=Pool.Status.ACTIVE,
            is_default=True,
        )
        .order_by('-season', 'slug')
        .first()
    )
    if default_pool:
        return default_pool

    return (
        Pool.objects.filter(family=family, status=Pool.Status.ACTIVE)
        .order_by('-season', 'slug')
        .first()
    )


def default_pool_name(*, season=None, competition='nfl'):
    # No season or competition in the name: every page that shows a pool
    # name already appends display_season + competition, so baking them in
    # here rendered doubled headers like
    # "NFL Pick'em - 2026 - 2027 - 2026-2027 NFL".
    return "Pick'em Pool"


def has_real_family_membership(membership):
    """Is this user a genuine participant in the membership's family?

    A saved membership (has a pk) is real. Superusers, though, are handed a
    synthetic never-saved owner membership for god-mode oversight (see
    require_family_membership) — it has no pk even in families where they hold
    a real row. So when there's no pk, fall back to checking for an actual
    active membership before rejecting: otherwise participant-only pages (like
    submitting picks) would 404 for a superuser in their own family.
    """
    if getattr(membership, 'pk', None):
        return True
    user = getattr(membership, 'user', None)
    family = getattr(membership, 'family', None)
    if user is None or family is None:
        return False
    return FamilyMembership.objects.filter(
        user=user,
        family=family,
        status=FamilyMembership.Status.ACTIVE,
    ).exists()


def generate_unique_slug(model, value, *, scoped_filters=None, max_length=80):
    base_slug = slugify(value)[:max_length].strip('-') or 'family'
    scoped_filters = scoped_filters or {}
    candidate = base_slug
    suffix = 2

    while model.objects.filter(slug=candidate, **scoped_filters).exists():
        suffix_text = f"-{suffix}"
        candidate = f"{base_slug[:max_length - len(suffix_text)]}{suffix_text}"
        suffix += 1

    return candidate


def normalize_invite_code(raw_code):
    raw_code = (raw_code or '').strip()
    if raw_code.startswith(('http://', 'https://')):
        parsed = urlparse(raw_code)
        path = parsed.path.rstrip('/')
        if '/invites/' in path:
            raw_code = path.rsplit('/invites/', 1)[-1].strip('/')
        else:
            raw_code = parse_qs(parsed.query).get('code', [raw_code])[0]
    return ''.join(
        char.lower()
        for char in raw_code
        if char.isalnum()
    )


def hash_invite_code(raw_code):
    normalized_code = normalize_invite_code(raw_code)
    digest = hashlib.sha256(normalized_code.encode('utf-8')).hexdigest()
    return f"sha256:{digest}"


def generate_invite_code():
    return secrets.token_urlsafe(24)


def get_family_pool_choices(user):
    choices = []
    for membership in get_real_user_family_memberships(user):
        family = membership.family
        pool = get_default_active_pool_for_family(family)
        choices.append({
            'membership': membership,
            'family': family,
            'pool': pool,
            'url': reverse(
                'family_pool_home',
                kwargs={'family_slug': family.slug, 'pool_slug': pool.slug},
            ) if pool else None,
        })
    return choices


def build_family_admin_sections(family, pool, user=None, pool_settings=None):
    route_kwargs = {'family_slug': family.slug, 'pool_slug': pool.slug}
    if pool_settings is None:
        pool_settings = PoolSettings.objects.filter(pool=pool).first()
    payment_tracking_on = bool(
        pool_settings and pool_settings.payment_tracking_enabled
    )
    sections = [
        {
            'label': 'Settings',
            'description': 'Family name, pool name, rules, and display settings.',
            'icon': 'fas fa-sliders-h',
            'url': reverse('family_pool_admin_settings', kwargs=route_kwargs),
            'status': 'Manage settings',
        },
        {
            'label': 'Banners',
            'description': 'Publish or deactivate the announcement banner shown across the family.',
            'icon': 'fas fa-bullhorn',
            'url': reverse('family_pool_admin_banners', kwargs=route_kwargs),
            'status': 'Manage banners',
        },
        {
            'label': 'Lobby Messages',
            'description': 'Publish longer commissioner updates for this pool lobby.',
            'icon': 'fas fa-newspaper',
            'url': reverse('family_pool_admin_publications', kwargs=route_kwargs),
            'status': 'Manage messages',
        },
        {
            'label': 'Members',
            'description': 'Review members, roles, and active status.',
            'icon': 'fas fa-user-shield',
            'url': reverse('family_pool_admin_members', kwargs=route_kwargs),
            'status': 'Manage members',
        },
        {
            'label': 'Payments',
            'description': 'Track who has paid this pool\'s entry fee.',
            'icon': 'fas fa-dollar-sign',
            'url': reverse('family_pool_admin_payments', kwargs=route_kwargs),
            'status': 'Manage payments',
            'requires_payment_tracking': True,
        },
        {
            'label': 'Invites',
            'description': 'Create and revoke family invite links.',
            'icon': 'fas fa-ticket-alt',
            'url': reverse('family_pool_admin_invites', kwargs=route_kwargs),
            'status': 'Manage invites',
        },
        {
            'label': 'Picks',
            'description': 'Tenant-scoped manual pick tools.',
            'icon': 'fas fa-clipboard-check',
            'url': reverse('family_pool_admin_picks', kwargs=route_kwargs),
            'status': 'Manage picks',
        },
        {
            'label': 'Winners',
            'description': 'Weekly winner and bonus point controls.',
            'icon': 'fas fa-trophy',
            'url': reverse('family_pool_admin_winners', kwargs=route_kwargs),
            'status': 'Manage winners',
        },
    ]
    # Site-wide operator tools (scheduler, cross-family settings, user blocking)
    # live in the superadmin console, not in a single family's admin. Surface a
    # single entry point, and only to superadmins.
    if user is not None and getattr(user, 'is_superuser', False):
        sections.append({
            'label': 'Super Admin',
            'description': 'Cross-family operator console — health, settings, users, jobs, and repair tools.',
            'icon': 'fas fa-user-shield',
            'url': '/superadmin/',
            'status': 'Open console',
        })
    # Opt-in sections stay hidden until the pool turns them on, so a
    # commissioner who has not enabled payment tracking never sees a card for a
    # page that would only tell them it is off.
    return [
        section for section in sections
        if not section.get('requires_payment_tracking') or payment_tracking_on
    ]


def get_current_week_context(gameseason):
    today = date.today()
    try:
        week_obj = GameWeeks.objects.get(date=today)
        return str(week_obj.weekNumber), week_obj.competition
    except GameWeeks.DoesNotExist:
        return '1', 'nfl'


def next_week_has_kicked_off(gameseason, competition, week):
    """True once week ``week + 1``'s first game has kicked off.

    Closes the lobby's "last week" window: the AI recap and the week-winner
    spotlight both stay up from the moment they exist until the next week's
    first kickoff (usually Thursday night). With no next-week game on file the
    window stays open -- deliberately including week 18, which has no week 19,
    so the season's last recap and winner stay up through the offseason.
    """
    next_kickoff = (
        GamesAndScores.objects.filter(
            gameseason=gameseason,
            competition=competition,
            gameWeek=str(int(week) + 1),
        )
        .order_by('startTimestamp')
        .values_list('startTimestamp', flat=True)
        .first()
    )
    return bool(next_kickoff) and timezone.now() >= next_kickoff


def build_week_winner_spotlight(pool, gameseason, week):
    """Lobby card data for ``week``'s crowned winner(s) in ``pool``.

    Returns ``None`` when nobody is crowned or the window has closed (see
    next_week_has_kicked_off). ``points`` is pick points plus the pool's winner
    bonus, matching the scores page's winner card. Co-winners (a tiebreaker
    chain that ends level) are all listed.
    """
    if next_week_has_kicked_off(gameseason, pool.competition, week):
        return None
    # userID is a string; order numerically ("2" before "10") like the Week
    # Points list.
    rows = sorted(
        userSeasonPoints.objects.filter(
            pool=pool, gameseason=gameseason, **{f'week_{week}_winner': True}
        ),
        key=lambda row: (0, int(row.userID), '') if str(row.userID).isdigit()
        else (1, 0, str(row.userID)),
    )
    if not rows:
        return None
    from pickem_api.weekly_winners import week_is_complete
    week_complete = week_is_complete(gameseason, str(week), pool.competition)
    scored_count = GamesAndScores.objects.filter(
        gameseason=gameseason, competition=pool.competition,
        gameWeek=str(week), gameScored=True,
    ).count()
    uids = [str(row.userID) for row in rows]
    avatars = build_user_display_maps(uids)[1]
    users = User.objects.in_bulk([int(uid) for uid in uids if uid.isdigit()])
    winners = []
    for row in rows:
        uid = str(row.userID)
        correct = (
            GamePicks.objects.filter(
                pool=pool, gameseason=gameseason, userID=uid,
                gameWeek=str(week), auto_pick=False, pick_correct=True,
            )
            .values('pick_game_id').distinct().count()
        )
        winners.append({
            'winner': row,
            'user': users.get(int(uid)) if uid.isdigit() else None,
            'avatar': avatars.get(uid),
            'points': (
                (getattr(row, f'week_{week}_points') or 0)
                + (getattr(row, f'week_{week}_bonus') or 0)
            ),
            'correct': correct,
            'is_perfect': week_complete and bool(scored_count) and correct == scored_count,
        })
    return {'week': week, 'winners': winners}


def build_week_points_summary(pool, gameseason, current_week, week_has_completed_game):
    """Ordered week-points rows for every member of ``pool`` this season.

    Week points default to 0 (a null ``week_N_points`` is coalesced to 0), so an
    unscored week shows all members at 0 rather than an empty list — mirroring
    the scores page, which lists ``notstarted`` games at 0-0. Rendering every
    member also keeps their ``data-user-id`` rows on the lobby so the live SSE
    update (Phase 3c) can patch points in place from kickoff; the template
    paginates the list client-side. Ordered by week points desc, then the
    crowned week winner (so a tiebreaker winner leads a points tie), then userID.

    ``rank`` is a number (1..N) only when ``week_has_completed_game`` is True;
    before the week's first game completes everyone is equal, so ``rank`` is
    ``None`` and the template shows a dash instead of a position.
    Returns ``[]`` when ``current_week`` is not a valid week number (1-18).
    """
    if not (str(current_week).isdigit() and 1 <= int(current_week) <= 18):
        return []
    week_points_field = f"week_{current_week}_points"
    week_winner_field = f"week_{current_week}_winner"
    week_points_rows = list(
        userSeasonPoints.objects.filter(pool=pool, gameseason=gameseason)
    )

    def _rank_key(row):
        # (points, crowned winner): the tiebreaker winner leads their points
        # tier and ranks above everyone they tied on points, as on the scores
        # page (co-winners share the rank).
        return (
            getattr(row, week_points_field) or 0,
            1 if getattr(row, week_winner_field) else 0,
        )

    def _sort_key(row):
        # Rank key desc (null points == 0), then userID ascending. userID is
        # stored as str(user.id), so tie-break numerically ("2" before "10")
        # rather than lexically; non-numeric ids sort after numeric ones. The
        # two id groups never compare tuple elements of mixed type (the 0/1 tag
        # separates them).
        week_points, is_winner = _rank_key(row)
        uid = str(row.userID)
        if uid.isdigit():
            return (-week_points, -is_winner, 0, int(uid))
        return (-week_points, -is_winner, 1, uid)

    week_points_rows.sort(key=_sort_key)
    week_points_user_ids = [
        int(points.userID)
        for points in week_points_rows
        if str(points.userID).isdigit()
    ]
    week_points_users = User.objects.in_bulk(week_points_user_ids)
    return [
        {
            'rank': (rank if week_has_completed_game else None),
            'points': points,
            'week_points': getattr(points, week_points_field) or 0,
            'is_winner': bool(getattr(points, week_winner_field)),
            'user': week_points_users.get(int(points.userID)) if str(points.userID).isdigit() else None,
        }
        for rank, points in competition_ranks(week_points_rows, _rank_key)
    ]


def competition_ranks(rows, score):
    """Standard competition ranking (1, 1, 3, ...) over rows already ordered by
    ``score`` descending. Yields ``(rank, row)``.

    Positional numbering with ``enumerate()`` cannot express a tie: eight
    players on the same total would read 1..8 instead of eight firsts followed
    by a ninth. Every rank a page displays goes through here or through the
    stored ``current_rank``, so the lobby, standings page and hero badge cannot
    disagree.
    """
    rank = 0
    seen = 0
    previous = None
    for row in rows:
        value = score(row)
        seen += 1
        if previous is None or value != previous:
            rank = seen
            previous = value
        yield rank, row


def season_rank_map(rows):
    """userID -> season rank for ``userSeasonPoints`` rows ordered by points.

    Prefers the rank ``update_rankings`` stored, which is what the hero badge
    reads (``pickem/context_processors.py``); falls back to computing the same
    competition ranking when the pipeline has not populated it yet, so a fresh
    pool never shows blanks where the hero shows a number.
    """
    rows = list(rows)
    computed = {
        str(row.userID): rank
        for rank, row in competition_ranks(rows, lambda r: r.total_points or 0)
    }
    # Prefer the stored rank ONLY when it agrees with the ordering we are about
    # to render. update_rankings is the only writer, and the superadmin repair
    # services recompute standings without it, so a stale current_rank can
    # disagree with current totals -- rendering a column that reads 3, 1, 2.
    # Agreement means the hero badge matches; disagreement means the pipeline
    # is behind and the list must still be internally consistent.
    stored = {
        str(row.userID): row.current_rank
        for row in rows
        if getattr(row, 'current_rank', None)
    }
    if stored == computed:
        return stored
    return computed


def redirect_to_default_pool_route(request, route_name, **route_kwargs):
    family_choices = get_family_pool_choices(request.user)
    if not family_choices:
        if getattr(request.user, 'is_superuser', False) and get_user_family_memberships(request.user):
            return redirect('family_picker')
        return redirect('onboarding')
    if len(family_choices) > 1:
        return redirect('family_picker')

    choice = family_choices[0]
    pool = choice.get('pool')
    if not pool:
        return redirect('onboarding')

    return redirect(
        route_name,
        family_slug=choice['family'].slug,
        pool_slug=pool.slug,
        **route_kwargs,
    )


def build_pick_id(pool, user, game):
    return f"{pool.id}-{user.id}-{game.id}"


def pool_allows_tiebreaker(pool):
    """Whether the pool collects tiebreaker predictions (defaults to True)."""
    settings = getattr(pool, 'settings', None) or PoolSettings.objects.filter(pool=pool).first()
    return settings.allow_tiebreaker if settings else True


def save_server_derived_pick(*, user, pool, game, selected_pick, tiebreaker_score=None, tiebreaker_yards=None):
    # update_or_create (row lock + IntegrityError retry) rather than
    # filter().first() then save(): two saves of the same pick can land
    # milliseconds apart (the tiebreaker card saves on both input change and
    # team tap), and a check-then-save let the loser 500 on the pk or on a
    # NULL pickadded. The loser now just updates the winner's row.
    fields = {
        'userEmail': user.email,
        'uid': user.id,
        'slug': game.slug,
        'competition': game.competition,
        'gameWeek': game.gameWeek,
        'gameyear': game.gameyear,
        'gameseason': game.gameseason,
        'pick': selected_pick,
        'tieBreakerScore': tiebreaker_score,
        'tieBreakerYards': tiebreaker_yards,
        # update_picks never revisits a scored game, so a commissioner's late
        # entry for one must be graded here or it would stay wrong forever.
        # Ungraded games (and ties, which have no winner) stay False.
        'pick_correct': bool(
            game.gameScored and game.gameWinner
            and selected_pick == game.gameWinner
        ),
    }
    # create_defaults replaces (not extends) defaults on insert.
    pick, _ = GamePicks.objects.update_or_create(
        pool=pool,
        userID=str(user.id),
        pick_game_id=game.id,
        defaults=fields,
        create_defaults={**fields, 'id': build_pick_id(pool, user, game)},
    )
    return pick


def get_multi_family_pick_target_pools(
    *,
    user,
    current_pool,
    game,
    apply_to_all_families=False,
    selected_pool_ids=None,
    always_include_current_when_selected=True,
):
    """Return active same-season pools this user can submit this game to."""
    if not apply_to_all_families:
        return [current_pool]

    pools = list(
        Pool.objects.filter(
            family__memberships__user=user,
            family__memberships__status=FamilyMembership.Status.ACTIVE,
            status=Pool.Status.ACTIVE,
            season=game.gameseason,
            competition=game.competition,
        )
        .select_related("family", "settings")
        .distinct()
        .order_by("family__name", "name")
    )

    by_id = {pool.id: pool for pool in pools}
    by_id[current_pool.id] = current_pool
    if selected_pool_ids:
        selected_ids = {current_pool.id} if always_include_current_when_selected else set()
        for pool_id in selected_pool_ids:
            try:
                selected_ids.add(int(pool_id))
            except (TypeError, ValueError):
                continue
        by_id = {
            pool_id: pool
            for pool_id, pool in by_id.items()
            if pool_id in selected_ids
        }

    return sorted(by_id.values(), key=lambda pool: (pool.id != current_pool.id, pool.family.name, pool.name))


def get_multi_family_pick_target_choices(*, user, current_pool, season, competition):
    pools = list(
        Pool.objects.filter(
            family__memberships__user=user,
            family__memberships__status=FamilyMembership.Status.ACTIVE,
            status=Pool.Status.ACTIVE,
            season=season,
            competition=competition,
        )
        .select_related("family", "settings")
        .distinct()
        .order_by("family__name", "name")
    )
    by_id = {pool.id: pool for pool in pools}
    by_id[current_pool.id] = current_pool
    return sorted(by_id.values(), key=lambda pool: (pool.id != current_pool.id, pool.family.name, pool.name))


def partition_target_pools_by_lock(game, pools, week_games=None):
    """Split target pools into (writable, locked) by each pool's lock state for this game.

    Locking is a function of (game, pool) because pools can use different
    ``picks_lock_mode`` values, so a single game may be open in one pool and
    locked in another. This is the single choke point every pick write must go
    through — do not write a pick to a pool without consulting it.

    ``week_games`` is an optional pre-fetched list of the game's week (same
    season/week/competition). Pass it when checking many games at once so the
    Sunday-1PM cutoff lookup doesn't re-query the week per pool.

    Returns:
        (writable, locked) where ``writable`` is a list of Pool objects and
        ``locked`` is a list of ``(pool, reason)`` tuples.
    """
    from pickem.utils import is_pick_locked_for_pool

    writable = []
    locked = []
    for pool in pools:
        is_locked, reason = is_pick_locked_for_pool(game, pool, week_games=week_games)
        if is_locked:
            locked.append((pool, reason))
        else:
            writable.append(pool)
    return writable, locked


def build_pool_lock_map(games, target_pools):
    """Map ``str(game_id) -> [locked pool ids]`` for the given games and pools.

    Consumed by the picks template so the "apply to all families" checkboxes can
    reflect, per game, which pools are already locked. Uses the same
    ``is_pick_locked_for_pool`` path as the write handlers so the UI can never
    disagree with server enforcement.
    """
    # Materialize once and reuse as the week-games window for every game so a
    # SUNDAY_1PM pool's cutoff lookup doesn't re-query the week per (game, pool).
    week_games = list(games)
    lock_map = {}
    for game in week_games:
        _writable, locked = partition_target_pools_by_lock(
            game, target_pools, week_games=week_games
        )
        lock_map[str(game.id)] = [pool.id for pool, _reason in locked]
    return lock_map


def get_invite_audit_context(request):
    return {
        'ip_address': request.META.get('REMOTE_ADDR'),
        'user_agent': request.META.get('HTTP_USER_AGENT', ''),
    }


def get_valid_invitation_for_code(raw_code):
    if not normalize_invite_code(raw_code):
        return None

    invitation = (
        FamilyInvitation.objects.select_for_update(of=('self',))
        .select_related('family', 'pool')
        .filter(code_hash=hash_invite_code(raw_code))
        .first()
    )
    if not invitation:
        return None

    now = timezone.now()
    if invitation.is_revoked:
        return None
    if invitation.expires_at and invitation.expires_at <= now:
        return None
    if invitation.max_uses is not None and invitation.use_count >= invitation.max_uses:
        return None
    if invitation.family.status != Family.Status.ACTIVE:
        return None

    if invitation.pool:
        if invitation.pool.status != Pool.Status.ACTIVE:
            return None
        if invitation.pool.family_id != invitation.family_id:
            return None
    elif not get_default_active_pool_for_family(invitation.family):
        return None

    return invitation


ENTRIES_LOCKED_MESSAGE = (
    "This pool locked its entries after Week 1, so new members can no longer join."
)
INVITE_EMAIL_MISMATCH_MESSAGE = (
    "This invite was issued for {recipient_email}. Sign in with that email to accept it."
)


def pool_entries_locked(pool):
    """True when the pool no longer accepts new entries (late-join policy)."""
    from pickem_api.weekly_winners import week_is_complete

    settings = getattr(pool, 'settings', None) or PoolSettings.objects.filter(pool=pool).first()
    if (
        not settings
        or settings.late_join_policy != PoolSettings.LateJoinPolicy.LOCK_AFTER_WEEK_1
    ):
        return False
    return week_is_complete(pool.season, 1, pool.competition)


def accept_invitation_for_user(request, raw_code):
    """Redeem an invite token. Returns (invitation, pool, membership, error) —
    the first three are None on failure, and error carries a user-facing
    message only when the failure deserves a specific explanation."""
    with transaction.atomic():
        invitation = get_valid_invitation_for_code(raw_code)
        if not invitation:
            return None, None, None, None

        pool = invitation.pool or get_default_active_pool_for_family(invitation.family)
        if not pool or pool.family_id != invitation.family_id:
            return None, None, None, None

        required_email = (invitation.recipient_email or '').strip().lower()
        user_email = (request.user.email or '').strip().lower()
        if required_email and user_email != required_email:
            return None, None, None, INVITE_EMAIL_MISMATCH_MESSAGE.format(
                recipient_email=invitation.recipient_email,
            )

        # Late-join policy: once Week 1 is complete, a lock_after_week_1 pool
        # only admits people who are already active members (re-activation of
        # an existing membership stays allowed).
        already_active_member = FamilyMembership.objects.filter(
            family=invitation.family,
            user=request.user,
            status=FamilyMembership.Status.ACTIVE,
        ).exists()
        if not already_active_member and pool_entries_locked(pool):
            return None, None, None, ENTRIES_LOCKED_MESSAGE

        membership, created = FamilyMembership.objects.select_for_update().get_or_create(
            family=invitation.family,
            user=request.user,
            defaults={
                'role': invitation.role,
                'status': FamilyMembership.Status.ACTIVE,
            },
        )
        previous_role = membership.role
        previous_status = membership.status
        if not created:
            # Redeeming an invite only ever upgrades: an OWNER/ADMIN
            # re-clicking a generic member share-link must keep their role
            # (a demotion here could leave the family with zero owners).
            if ROLE_ORDER[invitation.role] > ROLE_ORDER[membership.role]:
                membership.role = invitation.role
            membership.status = FamilyMembership.Status.ACTIVE
            membership.save(update_fields=['role', 'status', 'updated_at'])

        invitation.use_count += 1
        invitation.save(update_fields=['use_count', 'updated_at'])

        FamilyAuditLog.objects.create(
            family=invitation.family,
            pool=pool,
            actor=request.user,
            action=(
                FamilyAuditLog.Action.MEMBERSHIP_CREATED
                if created else FamilyAuditLog.Action.MEMBERSHIP_UPDATED
            ),
            target_type='FamilyMembership',
            target_id=str(membership.id),
            metadata={
                'source': 'invite_acceptance',
                'invitation_id': invitation.id,
                'role': membership.role,
                'previous_role': previous_role,
                'previous_status': previous_status,
                'status': membership.status,
            },
            **get_invite_audit_context(request),
        )

    return invitation, pool, membership, None


def render_invalid_invite(request, form=None, *, invite_code='', message=None):
    if form is None:
        form = JoinFamilyForm(initial={'code': invite_code} if invite_code else None)
    # Pass the error via context rather than form.add_error(): the link path
    # (accept_invite_link) hands us an UNBOUND form, and add_error() raises
    # AttributeError('cleaned_data') on an unvalidated form — which is what used
    # to 500 the wrong-account and already-used invite cases.
    return render(request, 'pickem/join_family.html', {
        'form': form,
        'invite_code': invite_code,
        'invite_error': message or "This invitation is invalid or unavailable.",
        'gameseason': get_season(),
    })


@login_required
def onboarding(request):
    context = {'gameseason': get_season()}
    return render(request, 'pickem/onboarding.html', context)


@login_required
def choose_username(request):
    """First-login username picker (issue #127).

    New accounts arrive here via RequireUsernameMiddleware carrying an
    auto-generated username (e.g. "Jim-1"). Once they claim a real one we set it
    on the User and flip ``username_confirmed`` so the gate lets them through.
    Users who have already confirmed skip this page entirely.
    """
    profile, _created = UserProfile.objects.get_or_create(user=request.user)
    if profile.username_confirmed:
        return redirect('index')

    form = ChooseUsernameForm(request.POST or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        request.user.username = form.cleaned_data['username']
        request.user.save(update_fields=['username'])
        profile.username_confirmed = True
        profile.save(update_fields=['username_confirmed'])
        messages.success(request, "Your username is set. Welcome aboard!")
        return redirect('index')

    return render(request, 'pickem/choose_username.html', {
        'form': form,
        'gameseason': get_season(),
    })


@login_required
def create_family(request):
    # New commissioners choose every rule up front instead of inheriting
    # silent defaults — the form starts from the PoolSettings model defaults.
    rules_initial = {
        field: getattr(PoolSettings(), field)
        for field in ADMIN_POOL_SETTINGS_FIELDS
    }
    form = CreateFamilyForm(request.POST or None, initial=rules_initial)

    if request.method == 'POST' and form.is_valid():
        # Never invite yourself: redeeming your own invite would overwrite
        # your commissioner role with the invite's member role.
        user_email = (request.user.email or '').strip().lower()
        invite_emails = [
            email for email in form.cleaned_data['invite_emails']
            if email.lower() != user_email
        ]
        with transaction.atomic():
            family = Family.objects.create(
                name=form.cleaned_data['name'],
                slug=generate_unique_slug(Family, form.cleaned_data['name']),
                status=Family.Status.ACTIVE,
            )
            pool = Pool.objects.create(
                family=family,
                name=default_pool_name(season=get_season(), competition='nfl'),
                slug=generate_unique_slug(
                    Pool,
                    'pickem-pool',
                    scoped_filters={'family': family},
                ),
                season=get_season(),
                competition='nfl',
                status=Pool.Status.ACTIVE,
                is_default=True,
            )
            settings_values = {
                field: form.cleaned_data[field]
                for field in ADMIN_POOL_SETTINGS_FIELDS
            }
            PoolSettings.objects.create(pool=pool, **settings_values)
            membership = FamilyMembership.objects.create(
                family=family,
                user=request.user,
                role=FamilyMembership.Role.OWNER,
                status=FamilyMembership.Status.ACTIVE,
            )

            audit_context = {
                'ip_address': request.META.get('REMOTE_ADDR'),
                'user_agent': request.META.get('HTTP_USER_AGENT', ''),
            }
            FamilyAuditLog.objects.create(
                family=family,
                pool=pool,
                actor=request.user,
                action=FamilyAuditLog.Action.MEMBERSHIP_CREATED,
                target_type='FamilyMembership',
                target_id=str(membership.id),
                metadata={
                    'role': membership.role,
                    'status': membership.status,
                    'source': 'create_family',
                },
                **audit_context,
            )
            FamilyAuditLog.objects.create(
                family=family,
                pool=pool,
                actor=request.user,
                action=FamilyAuditLog.Action.POOL_SETTINGS_UPDATED,
                target_type='Pool',
                target_id=str(pool.id),
                metadata={
                    'action': 'default_pool_created',
                    'season': pool.season,
                    'competition': pool.competition,
                    'is_default': pool.is_default,
                    'settings': {
                        field: str(value)
                        for field, value in settings_values.items()
                    },
                },
                **audit_context,
            )

            email_configured = resend_invite_email_is_configured()
            for email in invite_emails:
                invitation, raw_code = create_admin_invitation(
                    family=family,
                    pool=pool,
                    actor=request.user,
                    role=FamilyMembership.Role.MEMBER,
                    recipient_email=email,
                    expires_in_days=14,
                    request=request,
                    source='create_family',
                )
                if email_configured:
                    invite_link = request.build_absolute_uri(
                        reverse(
                            'accept_invite_link',
                            kwargs={'invite_code': raw_code},
                        )
                    )
                    transaction.on_commit(
                        lambda inv=invitation, link=invite_link, code=raw_code: (
                            send_family_invitation_email(
                                invitation=inv,
                                invite_link=link,
                                invite_code=code,
                            )
                        )
                    )

            messages.success(request, f"{family.name} is ready.")
            if invite_emails and email_configured:
                messages.success(
                    request,
                    f"Invite emails are on their way to {len(invite_emails)} "
                    f"{'person' if len(invite_emails) == 1 else 'people'}.",
                )
            elif invite_emails:
                messages.warning(
                    request,
                    f"{len(invite_emails)} invite(s) saved, but email sending isn't "
                    "configured yet — share the invite links from Admin → Invites.",
                )
        return redirect(
            'family_pool_home',
            family_slug=family.slug,
            pool_slug=pool.slug,
        )

    context = {
        'form': form,
        'gameseason': get_season(),
        'scoring_point_fields': [
            form['win_points'], form['tie_points'], form['weekly_winner_points'],
        ],
        'tiebreaker_fields': [
            form['primary_tiebreaker'], form['secondary_tiebreaker'],
        ],
        'rule_choice_fields': [
            form['pick_type'], form['missed_pick_policy'],
            form['late_join_policy'], form['payout_structure'],
        ],
    }
    return render(request, 'pickem/create_family.html', context)


@login_required
def join_family(request):
    form = JoinFamilyForm(
        request.POST or None,
        initial={'code': request.GET.get('code', '')},
    )

    if request.method == 'POST' and form.is_valid():
        invitation, pool, _membership, error = accept_invitation_for_user(
            request,
            form.cleaned_data['code'],
        )
        if invitation:
            messages.success(request, f"You joined {invitation.family.name}.")
            return redirect(
                'family_pool_home',
                family_slug=invitation.family.slug,
                pool_slug=pool.slug,
            )
        return render_invalid_invite(request, form, message=error)

    context = {
        'form': form,
        'gameseason': get_season(),
    }
    return render(request, 'pickem/join_family.html', context)


@login_required
def accept_invite_link(request, invite_code):
    invitation, pool, _membership, error = accept_invitation_for_user(request, invite_code)
    if invitation:
        messages.success(request, f"You joined {invitation.family.name}.")
        return redirect(
            'family_pool_home',
            family_slug=invitation.family.slug,
            pool_slug=pool.slug,
        )

    # The link didn't redeem. If it's simply spent/expired (no specific error)
    # but the signed-in user is already a member of that family, send them home
    # rather than showing an "invalid invite" page — re-clicking a used link is
    # a normal thing to do.
    if error is None:
        spent = FamilyInvitation.objects.select_related('family').filter(
            code_hash=hash_invite_code(invite_code),
        ).first()
        if spent and FamilyMembership.objects.filter(
            family=spent.family, user=request.user,
            status=FamilyMembership.Status.ACTIVE,
        ).exists():
            home_pool = spent.pool or get_default_active_pool_for_family(spent.family)
            if home_pool:
                messages.info(request, f"You're already in {spent.family.name}.")
                return redirect(
                    'family_pool_home',
                    family_slug=spent.family.slug,
                    pool_slug=home_pool.slug,
                )

    form = JoinFamilyForm(initial={'code': invite_code})
    return render_invalid_invite(request, form, invite_code=invite_code, message=error)


@require_http_methods(["POST"])
@family_member_required(minimum_role=FamilyMembership.Role.OWNER)
def create_family_invite(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    raw_code = generate_invite_code()

    with transaction.atomic():
        invitation = FamilyInvitation.objects.create(
            family=tenant_context.family,
            pool=tenant_context.pool,
            code_hash=hash_invite_code(raw_code),
            role=FamilyMembership.Role.MEMBER,
            expires_at=timezone.now() + timedelta(days=14),
            max_uses=1,
            created_by=request.user,
        )
        FamilyAuditLog.objects.create(
            family=tenant_context.family,
            pool=tenant_context.pool,
            actor=request.user,
            action=FamilyAuditLog.Action.INVITATION_CREATED,
            target_type='FamilyInvitation',
            target_id=str(invitation.id),
            metadata={
                'role': invitation.role,
                'expires_at': invitation.expires_at.isoformat(),
                'max_uses': invitation.max_uses,
            },
            **get_invite_audit_context(request),
        )

    context = {
        'family': tenant_context.family,
        'pool': tenant_context.pool,
        'membership': tenant_context.membership,
        'invite_link': request.build_absolute_uri(
            reverse('accept_invite_link', kwargs={'invite_code': raw_code})
        ),
        'gameseason': get_season(),
    }
    messages.success(request, "Invite created. Share the invite link now; it will not be shown again.")
    return render(request, 'pickem/family_pool_home.html', context)


@login_required
def family_picker(request):
    member_choices = get_family_pool_choices(request.user)
    visible_family_ids = {choice['family'].id for choice in member_choices}
    superadmin_choices = []
    if request.user.is_superuser:
        for membership in get_user_family_memberships(request.user):
            if membership.family_id in visible_family_ids:
                continue
            family = membership.family
            pool = get_default_active_pool_for_family(family)
            superadmin_choices.append({
                'membership': membership,
                'family': family,
                'pool': pool,
                'url': reverse(
                    'family_pool_home',
                    kwargs={'family_slug': family.slug, 'pool_slug': pool.slug},
                ) if pool else None,
                'is_superadmin_access': True,
            })
        # Oversight stats for each card, in two grouped queries rather than
        # per-family counts.
        family_ids = [choice['family'].id for choice in superadmin_choices]
        player_counts = dict(
            FamilyMembership.objects.filter(
                family_id__in=family_ids,
                status=FamilyMembership.Status.ACTIVE,
                user__is_active=True,
            )
            .order_by()
            .values('family_id')
            .annotate(n=Count('id'))
            .values_list('family_id', 'n')
        )
        pick_counts = dict(
            GamePicks.objects.filter(pool__family_id__in=family_ids, auto_pick=False)
            .order_by()
            .values('pool__family_id')
            .annotate(n=Count('id'))
            .values_list('pool__family_id', 'n')
        )
        for choice in superadmin_choices:
            choice['player_count'] = player_counts.get(choice['family'].id, 0)
            choice['pick_count'] = pick_counts.get(choice['family'].id, 0)

    if not member_choices and not superadmin_choices:
        return redirect('onboarding')

    context = {
        'family_choices': member_choices,
        'member_family_choices': member_choices,
        'superadmin_family_choices': superadmin_choices,
        # Idle families (Family.is_idle) get their own greyed section below the
        # active ones.
        'superadmin_active_choices': [
            c for c in superadmin_choices if not c['family'].is_idle
        ],
        'superadmin_idle_choices': [
            c for c in superadmin_choices if c['family'].is_idle
        ],
        'gameseason': get_season(),
    }
    return render(request, 'pickem/family_picker.html', context)


def build_pool_standings_stats(pool, gameseason, competition):
    """Per-user season stats for a pool's standings row: correct picks,
    accuracy, and perfect weeks.

    Pool-scoped and computed live from GamePicks (auto picks excluded, matching
    userStats), so the lobby's standings badges/columns never depend on the
    optional per-pool userStats rows the scheduled pipeline doesn't write.
    Returns ``{userID(str): {'correct', 'accuracy', 'perfect_weeks'}}``.
    """
    finished_ids = set(
        GamesAndScores.objects.filter(
            gameseason=gameseason, competition=competition, statusType='finished'
        ).values_list('id', flat=True)
    )
    if not finished_ids:
        return {}

    stats = {}
    graded = (
        GamePicks.objects.filter(
            pool=pool, gameseason=gameseason,
            pick_game_id__in=finished_ids,
        )
        .values('userID')
        .annotate(
            correct=Count('pick_game_id', filter=Q(pick_correct=True), distinct=True),
            total=Count('pick_game_id', distinct=True),
        )
    )
    for row in graded:
        uid = str(row['userID'])
        total = row['total'] or 0
        correct = row['correct'] or 0
        stats[uid] = {
            'correct': correct,
            'accuracy': round(correct / total * 100) if total else None,
            'perfect_weeks': 0,
            'weekly_accuracy': [],
        }

    # One per-week pass feeds two things: the weekly-accuracy series behind the
    # standings breakdown sparkline, and the perfect-week count.
    #
    # Perfect weeks: weeks where the user picked every game and got them all
    # right (mirrors update_stats' definition, scoped to this pool). Only
    # fully-complete weeks count — a perfect week means every game in the week
    # was picked correctly, which cannot be judged until the whole week is
    # final. Counting games "scored so far" mid-week would let a lone 1/1 pick
    # masquerade as a perfect week.
    from pickem_api.weekly_winners import week_is_complete
    scored_by_week = {}
    for week in GamesAndScores.objects.filter(
        gameseason=gameseason, competition=competition, gameScored=True
    ).values_list('gameWeek', flat=True):
        scored_by_week[week] = scored_by_week.get(week, 0) + 1
    complete_weeks = {
        wk: n for wk, n in scored_by_week.items()
        if week_is_complete(gameseason, wk, competition)
    }

    # Restricted to finished games so a pick on an unplayed game cannot inflate
    # the denominator. For a complete week this changes nothing (every game in
    # it is finished), so the perfect-week counts below are unaffected.
    per_week = (
        GamePicks.objects.filter(
            pool=pool, gameseason=gameseason, competition=competition,
            pick_game_id__in=finished_ids,
        )
        .values('userID', 'gameWeek')
        .annotate(
            correct=Count('pick_game_id', filter=Q(pick_correct=True), distinct=True),
            total=Count('pick_game_id', distinct=True),
        )
    )

    series_by_uid = {}
    for row in per_week:
        uid = str(row['userID'])
        entry = stats.setdefault(
            uid,
            {'correct': 0, 'accuracy': None, 'perfect_weeks': 0, 'weekly_accuracy': []},
        )
        row_total = row['total'] or 0
        row_correct = row['correct'] or 0

        if row_total:
            # gameWeek is stored as a string; sort and display it as a number.
            try:
                week_num = int(row['gameWeek'])
            except (TypeError, ValueError):
                week_num = None
            if week_num is not None:
                series_by_uid.setdefault(uid, []).append({
                    'week': week_num,
                    'accuracy': round(row_correct / row_total * 100),
                    'correct': row_correct,
                    'total': row_total,
                })

        scored_count = complete_weeks.get(row['gameWeek'], 0)
        if scored_count and row_correct == scored_count and row_total == scored_count:
            entry['perfect_weeks'] += 1

    for uid, series in series_by_uid.items():
        stats[uid]['weekly_accuracy'] = sorted(series, key=lambda e: e['week'])

    return stats


@family_member_required
def family_pool_home(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    family = tenant_context.family
    pool = tenant_context.pool
    gameseason = pool.season or get_season()
    current_week, current_competition = get_current_week_context(gameseason)

    standings_qs = (
        userSeasonPoints.objects.filter(pool=pool, gameseason=gameseason)
        .order_by('-total_points', 'userID')
    )
    top_standings = list(standings_qs)
    standing_user_ids = [
        int(points.userID)
        for points in top_standings
        if str(points.userID).isdigit()
    ]
    standing_users = User.objects.in_bulk(standing_user_ids)
    # Before any game has been scored this season everyone is even, so we hide
    # numbered positions and show a neutral marker instead of implying a rank.
    season_has_started = GamesAndScores.objects.filter(
        gameseason=gameseason,
        competition=current_competition,
        gameScored=True,
    ).exists()
    lobby_ranks = season_rank_map(top_standings)

    # Richer standings rows — avatar, per-pool correct/accuracy, weeks won,
    # perfect weeks, and last season's champion — so the lobby's Pool Standings
    # mirrors the global leaderboard's badges and stat columns.
    standings_stats = build_pool_standings_stats(pool, gameseason, current_competition)
    prev_champion_ids = {
        str(uid)
        for uid in userSeasonPoints.objects.filter(
            pool__family=family, gameseason=gameseason - 101, year_winner=True
        ).values_list('userID', flat=True)
        if uid
    }
    _, standing_avatars = build_user_display_maps(
        [str(points.userID) for points in top_standings]
    )
    week_winner_fields = [f'week_{week}_winner' for week in range(1, 19)]

    standings = []
    for points in top_standings:
        uid = str(points.userID)
        row_stats = standings_stats.get(uid, {})
        standings.append({
            'rank': lobby_ranks.get(uid) if season_has_started else None,
            'points': points,
            'user': standing_users.get(int(points.userID)) if uid.isdigit() else None,
            'avatar': standing_avatars.get(uid),
            'correct': row_stats.get('correct', 0),
            'accuracy': row_stats.get('accuracy'),
            'weeks_won': sum(1 for field in week_winner_fields if getattr(points, field, False)),
            'perfect_weeks': row_stats.get('perfect_weeks', 0),
            'prev_champion': uid in prev_champion_ids,
        })

    # Split off a top-3 podium (once the season is under way and there are
    # enough players) so the lobby can echo the global leaderboard's podium;
    # the rest fall through to the table below it.
    show_podium = season_has_started and len(standings) >= 3
    podium = standings[:3] if show_podium else []
    standings_table = standings[3:] if show_podium else standings

    # Every pool member's week points — 0 to start, all members shown; the
    # template paginates client-side. See build_week_points_summary(). Ranks are
    # hidden until this week has a scored game (before that everyone is at 0 and
    # equal), mirroring the season-wide season_has_started treatment above.
    week_has_completed_game = GamesAndScores.objects.filter(
        gameseason=gameseason,
        competition=current_competition,
        gameWeek=current_week,
        gameScored=True,
    ).exists()
    week_points_summary = build_week_points_summary(
        pool, gameseason, current_week, week_has_completed_game
    )
    # Blank filler tiles to square off the last row of the 3-column Week Points
    # grid on desktop. Only when the whole roster fits on one page (18 = the
    # template's page size, itself divisible by 3, so full pages never gap); the
    # template hides these on mobile, which is a single column.
    _week_points_count = len(week_points_summary)
    week_points_fillers = range(
        3 - _week_points_count % 3
        if _week_points_count and _week_points_count <= 18 and _week_points_count % 3
        else 0
    )

    recent_winners = []
    for week_num in range(1, 19):
        winner_field = f"week_{week_num}_winner"
        winner = (
            userSeasonPoints.objects.filter(
                pool=pool,
                gameseason=gameseason,
                **{winner_field: True},
            )
            .order_by('-total_points', 'userID')
            .first()
        )
        if winner:
            winner_user = None
            if str(winner.userID).isdigit():
                winner_user = User.objects.filter(id=int(winner.userID)).first()
            recent_winners.append({
                'week': week_num,
                'winner': winner,
                'user': winner_user,
            })
    recent_winners = recent_winners[-3:]

    # Enrich the shown winners with an avatar, how many correct picks they made
    # that week, and whether it was a perfect week (every scored game right).
    if recent_winners:
        from pickem_api.weekly_winners import week_is_complete
        winner_avatars = build_user_display_maps(
            [str(row['winner'].userID) for row in recent_winners]
        )[1]
        # Only fully-complete weeks can be perfect (every game final + graded);
        # excluding in-progress weeks keeps a partial "all scored-so-far right"
        # from reading as perfect.
        scored_by_week = {}
        for week_value in GamesAndScores.objects.filter(
            gameseason=gameseason, competition=current_competition, gameScored=True
        ).values_list('gameWeek', flat=True):
            scored_by_week[week_value] = scored_by_week.get(week_value, 0) + 1
        scored_by_week = {
            wk: n for wk, n in scored_by_week.items()
            if week_is_complete(gameseason, wk, current_competition)
        }
        for row in recent_winners:
            uid = str(row['winner'].userID)
            week_str = str(row['week'])
            correct = (
                GamePicks.objects.filter(
                    pool=pool, gameseason=gameseason, userID=uid,
                    gameWeek=week_str, auto_pick=False, pick_correct=True,
                )
                .values('pick_game_id').distinct().count()
            )
            scored_count = scored_by_week.get(week_str, 0)
            row['avatar'] = winner_avatars.get(uid)
            row['correct'] = correct
            # A pick is only correct on a scored game, so matching the scored
            # count means every game that week was picked right — a perfect week.
            row['is_perfect'] = bool(scored_count) and correct == scored_count

    current_week_games = GamesAndScores.objects.filter(
        gameseason=gameseason,
        gameWeek=current_week,
        competition=current_competition,
    ).order_by('startTimestamp', 'id')
    current_games = current_week_games.count()

    # Status-aware heading for the games section: "Live This Week" only makes
    # sense when something is actually live (or recently played).
    week_statuses = set(current_week_games.values_list('statusType', flat=True))
    snapshot_qs, snapshot_day = select_dashboard_snapshot_day(current_week_games)
    dashboard_snapshot_games = list(snapshot_qs.order_by('startTimestamp', 'id'))
    # The snapshot narrows to a single day on most weekdays, so a week-level
    # heading would claim to list games it is not showing. current_games is the
    # week count computed just above -- don't COUNT the same rows twice.
    showing_day_subset = (
        snapshot_day is not None and len(dashboard_snapshot_games) < current_games
    )

    first_kickoff = None
    games_section_subheading = ''
    if showing_day_subset:
        # Friday shows Thursday night's game: name the day rather than lying
        # about "today".
        games_section_heading = (
            "Today's Games"
            if snapshot_day == timezone.localdate()
            else f"{snapshot_day.strftime('%A')}'s Games"
        )
        games_section_subheading = f'Week {current_week}'
    elif 'inprogress' in week_statuses:
        games_section_heading = 'Live This Week'
    elif week_statuses and week_statuses == {'notstarted'}:
        games_section_heading = f'Upcoming: Week {current_week}'
        first_game = current_week_games.first()
        first_kickoff = first_game.startTimestamp if first_game else None
    elif week_statuses:
        games_section_heading = f'Week {current_week} Games'
    else:
        games_section_heading = 'Upcoming Games'
    attach_dashboard_pick_groups(
        dashboard_snapshot_games,
        pool=pool,
        family=family,
        viewer=request.user,
    )
    user_picks_count = GamePicks.objects.filter(
        pool=pool,
        gameseason=gameseason,
        gameWeek=current_week,
        competition=current_competition,
    )
    user_picks_count = current_user_picks(user_picks_count, request.user).count()
    if user_picks_count == 0:
        user_pick_status = 'pending'
    elif user_picks_count < current_games:
        user_pick_status = 'partial'
    else:
        user_pick_status = 'complete'

    # active_members feeds the lobby's member-count badge; the full roster
    # list lives on its own page.
    active_members = (
        FamilyMembership.objects.filter(
            family=family,
            status=FamilyMembership.Status.ACTIVE,
            user__is_active=True,
        )
        .select_related('user')
        .order_by('user__username')[:10]
    )
    # Every week's AI recap is kept and stays published (the scores page shows
    # each under its own week), so the lobby takes only the newest one
    # alongside the commissioner note.
    publications = list(
        FamilyPublication.objects.filter(
            family=family, pool=pool, is_published=True,
            source=FamilyPublication.Source.COMMISSIONER,
        ).select_related('author')[:1]
    )
    ai_recap = (
        FamilyPublication.objects.filter(
            family=family, pool=pool, is_published=True,
            source=FamilyPublication.Source.AI_WEEKLY_SUMMARY,
        ).select_related('author')
        .order_by(F('season').desc(nulls_last=True), F('week').desc(nulls_last=True), '-published_at')
        .first()
    )
    # Drop a stale AI weekly recap from the lobby once the *next* week's games
    # have kicked off -- last week's recap shouldn't hang over this week's live
    # slate. The scores page still shows it under its own week, so nothing is
    # lost.
    if ai_recap is not None:
        if not (ai_recap.week and next_week_has_kicked_off(
            gameseason, pool.competition, ai_recap.week
        )):
            publications.append(ai_recap)
            publications.sort(key=lambda p: p.published_at, reverse=True)
    # The latest crowned week's winner rides the same window as the recap: up
    # once the winner is crowned, down at the next week's first kickoff.
    week_winner_spotlight = (
        build_week_winner_spotlight(pool, gameseason, recent_winners[-1]['week'])
        if recent_winners else None
    )
    recent_message_posts = (
        MessageBoardPost.objects.filter(family=family, is_active=True)
        .select_related('user')
        .prefetch_related('user__socialaccount_set')
        .order_by('-is_pinned', '-created_at')[:4]
    )

    # The viewer's favorite-team logo for the lobby welcome badge.
    viewer_favorite_team = None
    viewer_profile = UserProfile.objects.filter(user=request.user).first()
    if viewer_profile and viewer_profile.favorite_team:
        viewer_favorite_team = Teams.objects.filter(
            teamNameSlug=viewer_profile.favorite_team
        ).first()

    # Commissioner getting-started card: setup links worth surfacing
    # prominently only before this pool's season is under way. Gated on the
    # family OWNER/ADMIN role — deliberately not UserProfile.is_commissioner,
    # which is a separate site-wide flag.
    #
    # The window closes at the first KICKOFF of this pool's season and
    # competition, not at `season_has_started` above — that one means "a game
    # has been scored", which flips several hours later.
    #
    # Scope is `pool.competition`, deliberately NOT the `current_competition`
    # resolved above: that one comes from today's GameWeeks row (falling back
    # to 'nfl'), so it describes the site's current slate rather than this
    # pool's. Where the two disagree, an unrelated kickoff could hide the card
    # or the pool's own kickoff could leave it up. See
    # test_pool_competition_drives_the_window_not_the_current_slate.
    #
    # No game row for this season+competition means nothing is scheduled yet,
    # so the card stays up.
    #
    # The role test runs first so a plain member never pays for the query.
    # One phase string rather than two booleans, so exactly one card can render.
    commissioner_card = ''
    if role_allows(tenant_context.membership.role, FamilyMembership.Role.ADMIN):
        season_kickoff = (
            GamesAndScores.objects.filter(
                gameseason=gameseason,
                competition=pool.competition,
            )
            .order_by('startTimestamp')
            .values_list('startTimestamp', flat=True)
            .first()
        )
        commissioner_card = (
            'preseason'
            if season_kickoff is None or timezone.now() < season_kickoff
            else 'inseason'
        )

    # Quiet nudge for an unpaid member, and only where the pool opted in.
    # Absence of a paid row means unpaid, so this is an existence check rather
    # than a join -- and it is scoped to this pool AND season, so paying in one
    # pool never silences another.
    pool_settings_row = PoolSettings.objects.filter(pool=pool).first()
    show_unpaid_notice = bool(
        pool_settings_row
        and pool_settings_row.payment_tracking_enabled
        and not PoolMemberPayment.objects.filter(
            pool=pool, user=request.user, gameseason=gameseason, paid=True
        ).exists()
    )
    unpaid_amount = (
        pool_settings_row.entry_fee_amount
        if pool_settings_row
        and pool_settings_row.entry_fee_enabled
        and pool_settings_row.entry_fee_amount
        else 0
    )

    context = {
        'family': family,
        'pool': pool,
        'membership': tenant_context.membership,
        'commissioner_card': commissioner_card,
        'show_unpaid_notice': show_unpaid_notice,
        'unpaid_amount': unpaid_amount,
        'gameseason': gameseason,
        'current_week': current_week,
        'current_competition': current_competition,
        'standings': standings,
        'podium': podium,
        'standings_table': standings_table,
        'season_has_started': season_has_started,
        'viewer_favorite_team': viewer_favorite_team,
        'espn_news': get_espn_nfl_news(6),
        'week_points_summary': week_points_summary,
        'week_points_fillers': week_points_fillers,
        'recent_winners': recent_winners,
        'current_week_games': dashboard_snapshot_games,
        'current_games': current_games,
        'games_section_heading': games_section_heading,
        'games_section_subheading': games_section_subheading,
        'first_kickoff': first_kickoff,
        'user_picks_count': user_picks_count,
        'user_pick_status': user_pick_status,
        'active_members': active_members,
        'publications': publications,
        'week_winner_spotlight': week_winner_spotlight,
        'recent_message_posts': recent_message_posts,
    }
    return render(request, 'pickem/family_pool_home.html', context)


@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    family = tenant_context.family
    pool = tenant_context.pool

    recent_audit_logs = (
        FamilyAuditLog.objects.filter(family=family)
        .select_related('actor', 'pool')
        .order_by('-created_at')[:12]
    )
    active_member_count = FamilyMembership.objects.filter(
        family=family,
        status=FamilyMembership.Status.ACTIVE,
        user__is_active=True,
    ).count()
    active_invite_count = FamilyInvitation.objects.filter(
        family=family,
        pool=pool,
        is_revoked=False,
    ).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
    ).count()
    pool_settings = PoolSettings.objects.filter(pool=pool).first()

    context = {
        'family': family,
        'pool': pool,
        'membership': tenant_context.membership,
        'gameseason': pool.season or get_season(),
        'recent_audit_logs': recent_audit_logs,
        'admin_sections': build_family_admin_sections(
            family, pool, request.user, pool_settings=pool_settings,
        ),
        'active_member_count': active_member_count,
        'active_invite_count': active_invite_count,
        'invites_url': reverse(
            'family_pool_admin_invites',
            kwargs={'family_slug': family.slug, 'pool_slug': pool.slug},
        ),
        'pool_settings': pool_settings,
    }
    return render(request, 'pickem/family_admin.html', context)


# PoolSettings fields managed by the family admin settings form. The form,
# initial values, audit metadata, and save path all iterate this list, so a
# new rule only needs a model field + form field + template input.
ADMIN_POOL_SETTINGS_FIELDS = [
    'picks_lock_mode',
    'allow_tiebreaker',
    'win_points',
    'tie_points',
    'weekly_winner_points',
    'primary_tiebreaker',
    'secondary_tiebreaker',
    'perfect_week_bonus_enabled',
    'perfect_week_bonus_amount',
    'entry_fee_enabled',
    'entry_fee_amount',
    'payment_tracking_enabled',
    'pick_type',
    'missed_pick_policy',
    'include_playoffs',
    'late_join_policy',
    'payout_structure',
]


def build_admin_settings_metadata(*, family, pool, settings, cleaned_data):
    before = {
        'family.name': family.name,
        'pool.name': pool.name,
    }
    after = {
        'family.name': cleaned_data['family_name'],
        'pool.name': cleaned_data['pool_name'],
    }
    for field in ADMIN_POOL_SETTINGS_FIELDS:
        before[f'settings.{field}'] = getattr(settings, field)
        after[f'settings.{field}'] = cleaned_data[field]
    changed_fields = [
        field for field, before_value in before.items()
        if before_value != after[field]
    ]
    return changed_fields, {
        'target_type': 'family_pool_settings',
        'family_id': family.id,
        'pool_id': pool.id,
        'changed_fields': changed_fields,
        'before': {field: before[field] for field in changed_fields},
        'after': {field: after[field] for field in changed_fields},
    }


@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin_settings(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    family = tenant_context.family
    pool = tenant_context.pool
    pool_settings, _created = PoolSettings.objects.get_or_create(pool=pool)

    initial = {
        'family_name': family.name,
        'pool_name': pool.name,
    }
    for field in ADMIN_POOL_SETTINGS_FIELDS:
        initial[field] = getattr(pool_settings, field)

    form = FamilyAdminSettingsForm(
        request.POST if request.method == 'POST' else None,
        request.FILES if request.method == 'POST' else None,
        initial=initial,
    )

    # The streaming handler has already run during CSRF multipart parsing.
    # Keep the user on the same bound form and avoid every persistence seam.
    if request.method == 'POST' and getattr(request, '_family_logo_upload_error', None) == 'file_too_large':
        form.add_error('logo', 'Choose an image smaller than 5 MB, then try again.')

    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            locked_family = Family.objects.select_for_update().get(id=family.id)
            locked_pool = Pool.objects.select_for_update().get(
                id=pool.id,
                family=locked_family,
            )
            locked_settings, _created = (
                PoolSettings.objects.select_for_update().get_or_create(pool=locked_pool)
            )
            changed_fields, metadata = build_admin_settings_metadata(
                family=locked_family,
                pool=locked_pool,
                settings=locked_settings,
                cleaned_data=form.cleaned_data,
            )

            processed_logo = None
            obsolete_logo_name = None
            if form.cleaned_data.get('logo'):
                try:
                    processed_logo = process_family_logo(
                        form.cleaned_data['logo'], form.cleaned_data['crop_data']
                    )
                except LogoValidationError as error:
                    error_messages = {
                        'file_too_large': 'Choose an image smaller than 5 MB, then try again.',
                        'invalid_crop': 'The logo selection could not be processed. Choose the image again and save settings.',
                        'invalid_image': 'We couldn\'t safely read that image. Choose a different JPEG, PNG, or WebP file.',
                        'too_many_pixels': 'We couldn\'t safely read that image. Choose a different JPEG, PNG, or WebP file.',
                    }
                    form.add_error('logo', error_messages.get(error.code, error_messages['invalid_image']))
                    processed_logo = None
                    # A form error must render the submitted ordinary fields,
                    # without mutating settings, audit records, or storage.
                    return render(request, 'pickem/family_admin_settings.html', {
                        'family': family, 'pool': pool, 'membership': tenant_context.membership,
                        'gameseason': pool.season or get_season(), 'form': form, 'pool_settings': pool_settings,
                        'scoring_point_fields': [form['win_points'], form['tie_points'], form['weekly_winner_points']],
                        'tiebreaker_fields': [form['primary_tiebreaker'], form['secondary_tiebreaker']],
                        'rule_choice_fields': [form['pick_type'], form['missed_pick_policy'], form['late_join_policy']],
                    })

            if form.cleaned_data.get('remove_logo'):
                obsolete_logo_name = locked_family.logo.name
                old_logo_present = bool(obsolete_logo_name)
                if old_logo_present:
                    locked_family.logo = None
                    locked_family.save(update_fields=['logo', 'updated_at'])
                    metadata['logo'] = {'before_present': True, 'after_present': False}
                    changed_fields.append('family.logo')

            if processed_logo is not None:
                old_logo_name = locked_family.logo.name
                old_logo_present = bool(old_logo_name)
                # Storage writes before the model row. Keep enough state to
                # compensate only the generated object if DB/audit fails.
                locked_family.logo.save('canonical.webp', processed_logo, save=False)
                new_logo_name = locked_family.logo.name
                try:
                    update_fields = ['logo', 'updated_at']
                    if 'family.name' in changed_fields:
                        locked_family.name = form.cleaned_data['family_name']
                        update_fields.append('name')
                    locked_family.save(update_fields=update_fields)
                    metadata['logo'] = {'before_present': old_logo_present, 'after_present': True}
                    changed_fields.append('family.logo')
                    obsolete_logo_name = old_logo_name
                except Exception:
                    locked_family.logo.storage.delete(new_logo_name)
                    locked_family.logo.name = old_logo_name
                    raise

            if changed_fields:
                family_fields = []
                if 'family.name' in changed_fields:
                    locked_family.name = form.cleaned_data['family_name']
                    family_fields.append('name')
                if family_fields and processed_logo is None:
                    locked_family.save(update_fields=family_fields + ['updated_at'])
                if 'pool.name' in changed_fields:
                    locked_pool.name = form.cleaned_data['pool_name']
                    locked_pool.save(update_fields=['name', 'updated_at'])
                settings_fields = []
                for field in ADMIN_POOL_SETTINGS_FIELDS:
                    if f'settings.{field}' in changed_fields:
                        setattr(locked_settings, field, form.cleaned_data[field])
                        settings_fields.append(field)
                if settings_fields:
                    locked_settings.save(update_fields=settings_fields + ['updated_at'])

                try:
                    FamilyAuditLog.objects.create(
                        family=locked_family,
                        pool=locked_pool,
                        actor=request.user,
                        action=FamilyAuditLog.Action.POOL_SETTINGS_UPDATED,
                        target_type='AdminSettings',
                        target_id=str(locked_pool.id),
                        metadata=metadata,
                        **get_invite_audit_context(request),
                    )
                except Exception:
                    if processed_logo is not None:
                        # The surrounding transaction restores the row; this
                        # compensates the separate storage write best-effort.
                        locked_family.logo.storage.delete(new_logo_name)
                        locked_family.logo.name = old_logo_name
                    raise
                if obsolete_logo_name:
                    transaction.on_commit(
                        lambda storage=locked_family.logo.storage,
                        family_id=locked_family.id,
                        logo_name=obsolete_logo_name: _delete_obsolete_family_logo(
                            storage, family_id, logo_name
                        )
                    )
                messages.success(request, "Settings updated.")
            else:
                messages.info(request, "No settings changes to save.")

        return redirect(
            'family_pool_admin_settings',
            family_slug=family.slug,
            pool_slug=pool.slug,
        )

    context = {
        'family': family,
        'pool': pool,
        'membership': tenant_context.membership,
        'gameseason': pool.season or get_season(),
        'form': form,
        'pool_settings': pool_settings,
        'scoring_point_fields': [
            form['win_points'], form['tie_points'], form['weekly_winner_points'],
        ],
        'tiebreaker_fields': [
            form['primary_tiebreaker'], form['secondary_tiebreaker'],
        ],
        'rule_choice_fields': [
            form['pick_type'], form['missed_pick_policy'],
            form['late_join_policy'],
        ],
    }
    return render(request, 'pickem/family_admin_settings.html', context)


@require_http_methods(["POST"])
@family_member_required(minimum_role=FamilyMembership.Role.OWNER)
def family_pool_admin_delete_family(request, family_slug, pool_slug):
    """Soft-delete (deactivate) a family — commissioner only.

    Never destroys data: members, picks, standings, and message history all
    stay in the database. Setting Family.status=INACTIVE makes every tenant
    page 404 (authz.resolve_family only resolves active families), drops the
    family from switchers/pickers, invalidates its invites, and stops the
    update pipeline from generating auto picks for it. A site admin can
    reactivate from the superadmin Families page.
    """
    tenant_context = request.tenant_context
    family = tenant_context.family
    confirmed_name = (request.POST.get('confirm_name') or '').strip()

    with transaction.atomic():
        locked_family = Family.objects.select_for_update().get(id=family.id)
        # Compare against the locked row, not the request-time snapshot — a
        # concurrent rename must not let a stale name deactivate the family.
        if confirmed_name != locked_family.name:
            messages.error(
                request,
                "The name you typed doesn't exactly match the family name, so "
                "nothing was deactivated.",
            )
            return redirect(
                'family_pool_admin_settings',
                family_slug=family.slug,
                pool_slug=tenant_context.pool.slug,
            )
        previous_status = locked_family.status
        if previous_status == Family.Status.ACTIVE:
            locked_family.status = Family.Status.INACTIVE
            locked_family.save(update_fields=['status', 'updated_at'])
            FamilyAuditLog.objects.create(
                family=locked_family,
                pool=tenant_context.pool,
                actor=request.user,
                action=FamilyAuditLog.Action.FAMILY_STATUS_UPDATED,
                target_type='Family',
                target_id=str(locked_family.id),
                metadata={
                    'source': 'family_admin_delete',
                    'previous_status': previous_status,
                    'status': locked_family.status,
                },
                **get_invite_audit_context(request),
            )

    messages.success(
        request,
        f"{family.name} has been deactivated. Nothing was deleted — members, "
        "picks, and standings are all preserved. Contact the site admin if "
        "you need it reactivated.",
    )
    return redirect('family_picker')


@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin_publications(request, family_slug, pool_slug):
    """Create, edit, publish, unpublish, and remove this pool's messages."""
    from django.core.paginator import Paginator

    tenant_context = request.tenant_context
    family, pool = tenant_context.family, tenant_context.pool
    publication_id = request.POST.get('publication_id') if request.method == 'POST' else None

    def get_publication():
        try:
            publication_pk = int(publication_id)
        except (TypeError, ValueError):
            return None
        if not 0 < publication_pk <= 2**31 - 1:
            return None
        return FamilyPublication.objects.filter(
            id=publication_pk, family=family, pool=pool
        ).first()

    def publish_exclusively(message, reviewed_by=None):
        """Publish within the message's source slot without affecting the other."""
        try:
            with transaction.atomic():
                # AI recaps are one per week and every week stays published,
                # so exclusivity there is only within the message's own week.
                slot = FamilyPublication.objects.filter(
                    family=family, pool=pool, source=message.source, is_published=True
                )
                if message.source == FamilyPublication.Source.AI_WEEKLY_SUMMARY:
                    slot = slot.filter(season=message.season, week=message.week)
                slot.exclude(id=message.id).update(is_published=False, published_at=None)
                message.is_published = True
                message.published_at = timezone.now()
                if (
                    message.source == FamilyPublication.Source.AI_WEEKLY_SUMMARY
                    and message.author_id is None and reviewed_by is not None
                ):
                    # For AI copy, author records the commissioner who approved
                    # publication rather than implying the model is a user.
                    message.author = reviewed_by
                message.save()
        except IntegrityError:
            return False
        return True

    action = request.POST.get('action') if request.method == 'POST' else None
    commissioner_publication = FamilyPublication.objects.filter(
        family=family, pool=pool, source=FamilyPublication.Source.COMMISSIONER
    ).first()
    form = FamilyPublicationForm(instance=commissioner_publication)
    if action in {'create', 'create_publish', 'edit'}:
        publication = get_publication() if action == 'edit' else commissioner_publication
        if action == 'edit' and publication is None:
            messages.error(request, 'That lobby message could not be found.')
        else:
            form = FamilyPublicationForm(request.POST, instance=publication)
            if form.is_valid():
                message = form.save(commit=False)
                publish_succeeded = True
                if publication is None:
                    message.family, message.pool = family, pool
                    message.author = request.user
                    message.source = FamilyPublication.Source.COMMISSIONER
                if action == 'create_publish':
                    publish_succeeded = publish_exclusively(message, reviewed_by=request.user)
                else:
                    message.save()
                if publish_succeeded:
                    FamilyAuditLog.objects.create(
                        family=family, pool=pool, actor=request.user,
                        action=FamilyAuditLog.Action.POOL_SETTINGS_UPDATED,
                        target_type='FamilyPublication', target_id=str(message.id),
                        metadata={'summary': f"Lobby message {'updated' if publication else ('published' if message.is_published else 'created')}: {message.title}"},
                        **get_invite_audit_context(request),
                    )
                    messages.success(request, 'Lobby message published.' if action == 'create_publish' else 'Lobby message saved.')
                    return redirect('family_pool_admin_publications', family_slug=family.slug, pool_slug=pool.slug)
                form.add_error(None, 'Another message was published at the same time. Please try again.')
    elif action in {'publish', 'unpublish', 'delete'}:
        publication = get_publication()
        if publication is None:
            messages.error(request, 'That lobby message could not be found.')
        elif action == 'delete':
            title, publication_id = publication.title, publication.id
            publication.delete()
            messages.success(request, 'Lobby message removed.')
            FamilyAuditLog.objects.create(
                family=family, pool=pool, actor=request.user,
                action=FamilyAuditLog.Action.POOL_SETTINGS_UPDATED,
                target_type='FamilyPublication', target_id=str(publication_id),
                metadata={'summary': f'Lobby message removed: {title}'},
                **get_invite_audit_context(request),
            )
        else:
            if action == 'publish':
                if not publish_exclusively(publication, reviewed_by=request.user):
                    messages.error(request, 'Another message was published at the same time. Please try again.')
                    return redirect('family_pool_admin_publications', family_slug=family.slug, pool_slug=pool.slug)
            else:
                publication.is_published = False
                publication.published_at = None
                publication.save(update_fields=['is_published', 'published_at', 'updated_at'])
            messages.success(request, f"Lobby message {'published' if publication.is_published else 'unpublished'}.")
            FamilyAuditLog.objects.create(
                family=family, pool=pool, actor=request.user,
                action=FamilyAuditLog.Action.POOL_SETTINGS_UPDATED,
                target_type='FamilyPublication', target_id=str(publication.id),
                metadata={'summary': f"Lobby message {'published' if publication.is_published else 'unpublished'}: {publication.title}"},
                **get_invite_audit_context(request),
            )
        return redirect('family_pool_admin_publications', family_slug=family.slug, pool_slug=pool.slug)
    elif action == 'generate_ai_summary':
        from django.conf import settings
        from pickem_api.ai_weekly_summaries import SummarySettings, generate_weekly_summary
        from pickem_api.weekly_winners import latest_complete_week

        week = latest_complete_week(pool.season or get_season())
        preview = False
        # Local-only escape hatch: lets commissioners inspect the visual and
        # review flow before the first Monday-night final.  It is impossible in
        # deployed mode because it requires both DEBUG and explicit mock mode.
        if week is None and settings.DEBUG and settings.OPENAI_WEEKLY_SUMMARIES_MOCK:
            available_weeks = [
                int(value) for value in GamesAndScores.objects.filter(
                    gameseason=pool.season or get_season(), gameWeek__regex=r'^\d+$'
                ).values_list('gameWeek', flat=True)
            ]
            if available_weeks:
                week, preview = max(available_weeks), True
        config = SummarySettings.from_django()
        if week is None:
            messages.error(request, 'There is no fully scored week available to summarize yet.')
        elif config.active and not (preview or config.mock):
            # A real recap is a writer call plus fact-check/revision passes --
            # often over a minute, past Cloudflare's request cutoff -- so hand
            # it to the scheduler process instead of running it in-request.
            from pickem_superadmin.jobs import queue_weekly_recap, scheduler_health

            if not scheduler_health()['alive']:
                messages.error(request, 'The background scheduler is not running, so the recap could not be queued. Please try again later.')
            else:
                queue_weekly_recap(pool.id, pool.season or get_season(), week)
                messages.success(request, f"Week {week} AI recap queued. It will appear here in a minute or two once it's written and fact-checked.")
        else:
            run = generate_weekly_summary(
                pool, pool.season or get_season(), week, force=True, preview=preview,
            )
            if run.status == 'success':
                if preview:
                    messages.success(request, f"Week {week} AI recap preview draft created for review.")
                else:
                    messages.success(request, f"Week {week} AI recap generated and published. Unpublish it below if you want to edit first.")
            elif run.status == 'disabled':
                messages.error(request, 'AI weekly recaps are disabled for this environment.')
            elif run.error_code == 'run_limit':
                messages.error(request, 'The automatic recap limit has been reached. Use Regenerate AI recap to create a replacement draft.')
            else:
                messages.error(request, 'The recap was not generated. Please try again later.')
        return redirect('family_pool_admin_publications', family_slug=family.slug, pool_slug=pool.slug)

    publications = FamilyPublication.objects.filter(
        family=family, pool=pool
    ).select_related('author').order_by('-created_at')

    return render(request, 'pickem/family_admin_publications.html', {
        'family': family, 'pool': pool, 'membership': tenant_context.membership,
        'gameseason': pool.season or get_season(),
        'publication_form': form,
        'publications': Paginator(publications, 10).get_page(request.GET.get('page')),
    })


@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin_banners(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    family = tenant_context.family
    pool = tenant_context.pool
    current_family_banners = (
        SiteBanner.objects.filter(family=family)
        .order_by('-is_active', '-priority', '-created_at')[:5]
    )
    banner_form = FamilyBannerForm()

    action = request.POST.get('action') if request.method == 'POST' else None

    if action == 'create_banner':
        banner_form = FamilyBannerForm(request.POST)
        if banner_form.is_valid():
            with transaction.atomic():
                SiteBanner.objects.filter(
                    family=family, is_active=True
                ).update(is_active=False)
                banner = banner_form.save(commit=False)
                banner.family = family
                banner.is_active = True
                banner.start_date = timezone.now()
                banner.save()
                FamilyAuditLog.objects.create(
                    family=family,
                    pool=pool,
                    actor=request.user,
                    action=FamilyAuditLog.Action.POOL_SETTINGS_UPDATED,
                    target_type='SiteBanner',
                    target_id=str(banner.id),
                    metadata={'summary': f'Banner published: {banner.title}'},
                    **get_invite_audit_context(request),
                )
            messages.success(request, "Banner published.")
            return redirect(
                'family_pool_admin_banners',
                family_slug=family.slug,
                pool_slug=pool.slug,
            )

    elif action == 'deactivate_banner':
        banner_id = request.POST.get('banner_id')
        banner = None
        try:
            banner_pk = int(banner_id)
        except (TypeError, ValueError):
            banner_pk = None
        # Bounds-check before the query: a huge numeric string would pass
        # isdigit()-style checks but overflow the integer PK column (DataError).
        if banner_pk is not None and 0 < banner_pk <= 2**31 - 1:
            banner = SiteBanner.objects.filter(
                id=banner_pk,
                family=family,
            ).first()
        if banner:
            banner.is_active = False
            banner.save(update_fields=['is_active', 'updated_at'])
            FamilyAuditLog.objects.create(
                family=family,
                pool=pool,
                actor=request.user,
                action=FamilyAuditLog.Action.POOL_SETTINGS_UPDATED,
                target_type='SiteBanner',
                target_id=str(banner.id),
                metadata={'summary': f'Banner deactivated: {banner.title}'},
                **get_invite_audit_context(request),
            )
            messages.success(request, "Banner deactivated.")
        else:
            messages.info(request, "That banner could not be found.")
        return redirect(
            'family_pool_admin_banners',
            family_slug=family.slug,
            pool_slug=pool.slug,
        )

    context = {
        'family': family,
        'pool': pool,
        'membership': tenant_context.membership,
        'gameseason': pool.season or get_season(),
        'banner_form': banner_form,
        'current_family_banners': current_family_banners,
    }
    return render(request, 'pickem/family_admin_banners.html', context)


@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin_members(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    family = tenant_context.family
    pool = tenant_context.pool
    memberships = (
        FamilyMembership.objects.filter(family=family)
        .select_related('user')
        .order_by('status', 'role', 'user__username', 'id')
    )

    context = {
        'family': family,
        'pool': pool,
        'membership': tenant_context.membership,
        'gameseason': pool.season or get_season(),
        'memberships': memberships,
        'role_choices': FamilyMembership.Role.choices,
        'status_choices': FamilyMembership.Status.choices,
        'can_manage_members': (
            tenant_context.membership.role == FamilyMembership.Role.OWNER
        ),
    }
    return render(request, 'pickem/family_admin_members.html', context)


def _membership_update_metadata(*, target_membership, previous_role, previous_status, actor):
    return {
        'target_membership_id': target_membership.id,
        'target_user_id': target_membership.user_id,
        'previous_role': previous_role,
        'new_role': target_membership.role,
        'previous_status': previous_status,
        'new_status': target_membership.status,
        'actor_id': actor.id,
    }


def get_invite_role_choices_for_membership(membership):
    if membership.role == FamilyMembership.Role.OWNER:
        return [FamilyMembership.Role.MEMBER, FamilyMembership.Role.ADMIN]
    return [FamilyMembership.Role.MEMBER]


def get_admin_pick_week(request, pool):
    requested_week = request.POST.get('week') if request.method == 'POST' else request.GET.get('week')
    if requested_week:
        form = forms.IntegerField(min_value=1, max_value=18)
        try:
            return str(form.clean(requested_week))
        except forms.ValidationError:
            return None
    week, _competition = get_current_week_context(pool.season or get_season())
    return str(week)


def get_admin_winner_week(request, pool):
    requested_week = request.POST.get('week_number') if request.method == 'POST' else request.GET.get('week')
    if requested_week:
        form = forms.IntegerField(min_value=1, max_value=18)
        try:
            return form.clean(requested_week)
        except forms.ValidationError:
            return None
    week, _competition = get_current_week_context(pool.season or get_season())
    form = forms.IntegerField(min_value=1, max_value=18)
    try:
        return form.clean(week)
    except forms.ValidationError:
        return 1


def get_manual_pick_members(family):
    return (
        FamilyMembership.objects.filter(
            family=family,
            status=FamilyMembership.Status.ACTIVE,
            user__is_active=True,
        )
        .select_related('user')
        .order_by('user__username', 'id')
    )


def resolve_manual_pick_target_user(family, target_user_id):
    membership = (
        FamilyMembership.objects.filter(
            family=family,
            user_id=target_user_id,
            status=FamilyMembership.Status.ACTIVE,
            user__is_active=True,
        )
        .select_related('user')
        .first()
    )
    if not membership:
        raise Http404()
    return membership.user


def get_manual_pick_games(pool, week):
    return GamesAndScores.objects.filter(
        gameseason=pool.season,
        competition=pool.competition,
        gameWeek=str(week),
    ).order_by('startTimestamp', 'id')


def resolve_manual_pick_game(pool, *, game_id, week):
    try:
        return GamesAndScores.objects.get(
            id=game_id,
            gameseason=pool.season,
            competition=pool.competition,
            gameWeek=str(week),
        )
    except GamesAndScores.DoesNotExist:
        raise Http404()


def manual_pick_audit_metadata(*, previous_pick, new_pick, target_user, game, actor):
    return {
        'previous_pick': previous_pick,
        'new_pick': new_pick,
        'target_user_id': target_user.id,
        'game_id': game.id,
        'week': str(game.gameWeek),
        'actor_id': actor.id,
    }


def recalculate_season_total(points_row):
    total_points = 0
    for week in range(1, 19):
        total_points += getattr(points_row, f"week_{week}_points", 0) or 0
        total_points += getattr(points_row, f"week_{week}_bonus", 0) or 0
    points_row.total_points = total_points
    return total_points


def get_week_winner_candidates(family, pool, week):
    pick_rows = (
        GamePicks.objects.filter(
            pool=pool,
            gameseason=pool.season,
            competition=pool.competition,
            gameWeek=str(week),
            pick_correct=True,
        )
        .values('uid')
        .annotate(wins=Count('uid'))
        .order_by('-wins', 'uid')
    )
    if not pick_rows:
        return []

    active_memberships = {
        membership.user_id: membership.user
        for membership in FamilyMembership.objects.filter(
            family=family,
            status=FamilyMembership.Status.ACTIVE,
            user__is_active=True,
            user_id__in=[row['uid'] for row in pick_rows],
        ).select_related('user')
    }
    standing_user_ids = set(
        userSeasonPoints.objects.filter(
            pool=pool,
            gameseason=pool.season,
            userID__in=[str(user_id) for user_id in active_memberships],
        ).values_list('userID', flat=True)
    )

    candidates = []
    for row in pick_rows:
        user = active_memberships.get(row['uid'])
        if user and str(user.id) in standing_user_ids:
            candidates.append({'user': user, 'uid': user.id, 'wins': row['wins']})
    return candidates


def get_perfect_week_members(family, pool, week):
    """Members who personally picked every scored game of the week correctly.

    Auto picks don't count — a perfect week (and its cash bonus, when the pool
    enables one) has to be earned by the member's own picks.

    Only awarded once the week is fully complete: a perfect week means every
    game in the week was picked right, which cannot be judged (nor its bonus
    paid) until every game is final. Otherwise, mid-week, a member whose only
    graded pick so far is correct would wrongly qualify.
    """
    from pickem_api.weekly_winners import week_is_complete
    if not week_is_complete(pool.season, week, pool.competition):
        return []
    scored_games = GamesAndScores.objects.filter(
        gameseason=pool.season,
        competition=pool.competition,
        gameWeek=str(week),
        gameScored=True,
    ).count()
    if not scored_games:
        return []

    rows = (
        GamePicks.objects.filter(
            pool=pool,
            gameseason=pool.season,
            gameWeek=str(week),
            auto_pick=False,
        )
        .order_by()
        .values('uid')
        .annotate(
            total=Count('id'),
            correct=Count('id', filter=Q(pick_correct=True)),
        )
    )
    perfect_uids = [
        row['uid'] for row in rows
        if row['uid'] is not None
        and row['total'] == scored_games
        and row['correct'] == scored_games
    ]
    if not perfect_uids:
        return []

    return [
        membership.user
        for membership in FamilyMembership.objects.filter(
            family=family,
            status=FamilyMembership.Status.ACTIVE,
            user__is_active=True,
            user_id__in=perfect_uids,
        ).select_related('user')
    ]


def resolve_week_winner_row(family, pool, winner_uid):
    membership = (
        FamilyMembership.objects.filter(
            family=family,
            user_id=winner_uid,
            status=FamilyMembership.Status.ACTIVE,
            user__is_active=True,
        )
        .select_related('user')
        .first()
    )
    if not membership:
        raise Http404()

    points_row = (
        userSeasonPoints.objects.select_for_update()
        .filter(
            pool=pool,
            gameseason=pool.season,
            userID=str(membership.user_id),
        )
        .first()
    )
    if not points_row:
        raise Http404()
    return membership.user, points_row


def week_winner_audit_metadata(*, week, previous_row, new_row, actor, bonus_points):
    return {
        'week': week,
        'previous_winner_user_id': int(previous_row.userID) if previous_row else None,
        'previous_winner_row_id': previous_row.id if previous_row else None,
        'new_winner_user_id': int(new_row.userID),
        'new_winner_row_id': new_row.id,
        'bonus_points': bonus_points,
        'actor_id': actor.id,
    }


def json_tenant_admin_context(request, family_slug, pool_slug):
    try:
        return require_tenant_context(
            request.user,
            family=family_slug,
            pool=pool_slug,
            minimum_role=FamilyMembership.Role.ADMIN,
        ), None
    except AuthenticationRequired:
        return None, JsonResponse(
            {'success': False, 'error': 'authentication_required'},
            status=401,
        )
    except TenantNotFound:
        return None, JsonResponse(
            {'success': False, 'error': 'not_found'},
            status=404,
        )
    except PermissionDeniedForTenant:
        return None, JsonResponse(
            {'success': False, 'error': 'permission_denied'},
            status=403,
        )


def render_family_admin_picks(request, tenant_context, form=None, *, status=200):
    from pickem.utils import is_pick_locked_for_pool

    family = tenant_context.family
    pool = tenant_context.pool
    selected_week = get_admin_pick_week(request, pool) or '1'
    members = get_manual_pick_members(family)
    games = list(get_manual_pick_games(pool, selected_week))
    for game in games:
        # Commissioners may save past the lock; the badge just makes it
        # visible that this pick would be a late entry.
        game.manual_pick_locked, _reason = is_pick_locked_for_pool(game, pool, week_games=games)

    # Keep the member selected across saves (?member= on the redirect) and
    # across a failed submit (the posted target), so a commissioner entering a
    # whole week for one person never has to re-pick them from the list.
    raw_member = request.POST.get('target_user_id') if request.method == 'POST' else request.GET.get('member')
    member_ids = {member.user_id for member in members}
    try:
        selected_member_id = int(raw_member) if raw_member else None
    except (TypeError, ValueError):
        selected_member_id = None
    if selected_member_id not in member_ids:
        selected_member_id = None

    # On a failed submit, hand the staged picks back so the batch isn't lost.
    staged_picks = []
    if request.method == 'POST':
        game_ids = request.POST.getlist('game_id')
        picks = request.POST.getlist('pick')
        scores = request.POST.getlist('tieBreakerScore')
        yards = request.POST.getlist('tieBreakerYards')
        for index, (game_id, pick) in enumerate(zip(game_ids, picks)):
            staged_picks.append({
                'game_id': game_id,
                'pick': pick,
                'tieBreakerScore': scores[index] if index < len(scores) else '',
                'tieBreakerYards': yards[index] if index < len(yards) else '',
            })

    context = {
        'family': family,
        'pool': pool,
        'membership': tenant_context.membership,
        'gameseason': pool.season or get_season(),
        'selected_week': selected_week,
        'week_choices': range(1, 19),
        'members': members,
        'selected_member_id': selected_member_id,
        'games': games,
        'staged_picks': staged_picks,
        'pool_allow_tiebreaker': pool_allows_tiebreaker(pool),
        'form': form,
        'pick_lookup_url': reverse(
            'family_pool_admin_pick_user_picks',
            kwargs={'family_slug': family.slug, 'pool_slug': pool.slug},
        ),
    }
    return render(request, 'pickem/family_admin_picks.html', context, status=status)


def render_family_admin_winners(request, tenant_context, form=None, *, status=200):
    family = tenant_context.family
    pool = tenant_context.pool
    selected_week = get_admin_winner_week(request, pool)
    if selected_week is None:
        selected_week = 1
    winner_field = f"week_{selected_week}_winner"
    candidates = get_week_winner_candidates(family, pool, selected_week)
    current_winner = (
        userSeasonPoints.objects.filter(
            pool=pool,
            gameseason=pool.season,
            **{winner_field: True},
        )
        .order_by('id')
        .first()
    )
    current_winner_name = None
    if current_winner:
        current_winner_name = (
            User.objects.filter(id=current_winner.userID)
            .values_list('username', flat=True)
            .first()
            or current_winner.userID
        )
    pool_settings = PoolSettings.objects.filter(pool=pool).first() or PoolSettings()
    context = {
        'family': family,
        'pool': pool,
        'membership': tenant_context.membership,
        'gameseason': pool.season or get_season(),
        'selected_week': selected_week,
        'week_choices': range(1, 19),
        'candidates': candidates,
        'current_winner': current_winner,
        'current_winner_name': current_winner_name,
        'form': form,
        'pool_settings': pool_settings,
        'perfect_week_members': get_perfect_week_members(family, pool, selected_week),
        'can_override': tenant_context.membership.role == FamilyMembership.Role.OWNER,
    }
    return render(request, 'pickem/family_admin_winners.html', context, status=status)


def _payment_rows(pool, gameseason):
    """Active members joined to their payment row for this pool + season.

    A member with no row is unpaid -- that is the whole point of the absence
    convention, so this must LEFT JOIN in Python rather than filter rows out.
    """
    memberships = (
        FamilyMembership.objects.filter(
            family=pool.family,
            status=FamilyMembership.Status.ACTIVE,
            user__is_active=True,
        )
        .select_related('user')
        .order_by('user__username')
    )
    payments = {
        p.user_id: p
        for p in PoolMemberPayment.objects.filter(
            pool=pool, gameseason=gameseason
        ).select_related('marked_by')
    }
    rows = []
    for membership in memberships:
        payment = payments.get(membership.user_id)
        rows.append({
            'user': membership.user,
            'membership': membership,
            'payment': payment,
            'paid': bool(payment and payment.paid),
        })
    return rows


@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin_payments(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    family = tenant_context.family
    pool = tenant_context.pool
    gameseason = pool.season or get_season()
    pool_settings = PoolSettings.objects.filter(pool=pool).first()
    tracking_enabled = bool(pool_settings and pool_settings.payment_tracking_enabled)

    if request.method == 'POST':
        if not tracking_enabled:
            # Defence in depth: the UI hides the controls, but a stale form must
            # not be able to write payment rows for a pool that opted out.
            return HttpResponseForbidden('Payment tracking is disabled for this pool.')

        # Bounds-check before the query: a huge numeric string passes
        # isdigit() but overflows the integer PK column (DataError -> 500).
        # Same guard the banner path uses.
        try:
            target_user_pk = int(request.POST.get('user_id') or '')
        except (TypeError, ValueError):
            raise Http404()
        if not 0 < target_user_pk <= 2 ** 31 - 1:
            raise Http404()
        target = (
            FamilyMembership.objects.filter(
                family=family,
                user_id=target_user_pk,
                status=FamilyMembership.Status.ACTIVE,
                user__is_active=True,
            )
            .select_related('user')
            .first()
        )
        if target is None:
            raise Http404()

        paid = request.POST.get('paid') == 'on'
        note = (request.POST.get('note') or '').strip()[:200]
        # One transaction: a payment recorded without its audit row is exactly
        # what the audit table exists to prevent.
        with transaction.atomic():
            payment, _created = PoolMemberPayment.objects.update_or_create(
                pool=pool,
                user=target.user,
                gameseason=gameseason,
                defaults={
                    'paid': paid,
                    'note': note,
                    'marked_by': request.user,
                    'marked_at': timezone.now(),
                },
            )
            FamilyAuditLog.objects.create(
                family=family,
                pool=pool,
                actor=request.user,
                action=FamilyAuditLog.Action.PAYMENT_UPDATED,
                target_type='PoolMemberPayment',
                target_id=str(payment.id),
                metadata={
                    'target_user_id': target.user_id,
                    'gameseason': gameseason,
                    'paid': paid,
                    'summary': (
                        f'Marked {target.user.username} '
                        f'{"paid" if paid else "unpaid"} for {gameseason}'
                    ),
                },
                **get_invite_audit_context(request),
            )
        messages.success(
            request,
            f'{target.user.username} marked {"paid" if paid else "unpaid"}.',
        )
        return redirect('family_pool_admin_payments',
                        family_slug=family.slug, pool_slug=pool.slug)

    rows = _payment_rows(pool, gameseason) if tracking_enabled else []
    paid_count = sum(1 for row in rows if row['paid'])
    entry_fee = (pool_settings.entry_fee_amount if pool_settings else 0) or 0
    context = {
        'family': family,
        'pool': pool,
        'membership': tenant_context.membership,
        'gameseason': gameseason,
        'tracking_enabled': tracking_enabled,
        'rows': rows,
        'paid_count': paid_count,
        'member_count': len(rows),
        'entry_fee_amount': entry_fee,
        'collected_amount': paid_count * entry_fee if entry_fee else 0,
        'settings_url': reverse(
            'family_pool_admin_settings',
            kwargs={'family_slug': family.slug, 'pool_slug': pool.slug},
        ),
    }
    return render(request, 'pickem/family_admin_payments.html', context)


@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin_winners(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    if request.method == 'GET':
        return render_family_admin_winners(request, tenant_context)

    if tenant_context.membership.role != FamilyMembership.Role.OWNER:
        return HttpResponseForbidden('Permission denied.')

    form = FamilyWeekWinnerForm(request.POST)
    if not form.is_valid():
        return render_family_admin_winners(request, tenant_context, form, status=400)

    week = form.cleaned_data['week_number']
    winner_field = f"week_{week}_winner"
    bonus_field = f"week_{week}_bonus"
    family = tenant_context.family
    pool = tenant_context.pool

    with transaction.atomic():
        pool_settings = PoolSettings.objects.filter(pool=pool).first()
        bonus_points = (
            pool_settings.weekly_winner_points if pool_settings
            else PoolSettings._meta.get_field('weekly_winner_points').default
        )
        previous_winner = (
            userSeasonPoints.objects.select_for_update()
            .filter(
                pool=pool,
                gameseason=pool.season,
                **{winner_field: True},
            )
            .order_by('id')
            .first()
        )
        _winner_user, winner_row = resolve_week_winner_row(
            family,
            pool,
            form.cleaned_data['winner_uid'],
        )
        affected_rows = list(
            userSeasonPoints.objects.select_for_update().filter(
                pool=pool,
                gameseason=pool.season,
            )
        )
        for points_row in affected_rows:
            if getattr(points_row, winner_field, False) or (points_row.id == winner_row.id):
                setattr(points_row, winner_field, points_row.id == winner_row.id)
                setattr(points_row, bonus_field, bonus_points if points_row.id == winner_row.id else 0)
                recalculate_season_total(points_row)
                points_row.save(update_fields=[winner_field, bonus_field, 'total_points', 'playerUpdated'])

        winner_row.refresh_from_db()
        FamilyAuditLog.objects.create(
            family=family,
            pool=pool,
            actor=request.user,
            action=FamilyAuditLog.Action.WEEK_WINNER_UPDATED,
            target_type='userSeasonPoints',
            target_id=str(winner_row.id),
            metadata=week_winner_audit_metadata(
                week=week,
                previous_row=previous_winner,
                new_row=winner_row,
                actor=request.user,
                bonus_points=bonus_points,
            ),
            **get_invite_audit_context(request),
        )

    messages.success(request, f"Week {week} winner updated.")
    return redirect(
        f"{reverse('family_pool_admin_winners', kwargs={'family_slug': family.slug, 'pool_slug': pool.slug})}?week={week}"
    )


@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin_picks(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    if request.method == 'GET':
        return render_family_admin_picks(request, tenant_context)

    form = FamilyManualPickForm(request.POST)
    if not form.is_valid():
        return render_family_admin_picks(request, tenant_context, form, status=400)

    from pickem.utils import is_pick_locked_for_pool

    family = tenant_context.family
    pool = tenant_context.pool
    week = form.cleaned_data['week']
    # Scope failures re-render with the batch handed back (400) rather than a
    # bare 404 page, which would throw away every staged pick without saying why.
    try:
        target_user = resolve_manual_pick_target_user(
            family,
            form.cleaned_data['target_user_id'],
        )
    except Http404:
        form.add_error(None, "That member is no longer an active member of this family.")
        return render_family_admin_picks(request, tenant_context, form, status=400)

    # Validate the whole batch before writing anything: one bad entry saves
    # none, so the commissioner never has to work out which half landed.
    resolved = []
    for index, entry in enumerate(form.cleaned_data['entries'], start=1):
        try:
            game = resolve_manual_pick_game(pool, game_id=entry['game_id'], week=week)
        except Http404:
            form.add_error(
                None,
                f"Pick {index}: game #{entry['game_id']} is not a week {week} game in {pool.name}.",
            )
            return render_family_admin_picks(request, tenant_context, form, status=400)
        if entry['pick'] not in (game.homeTeamSlug, game.awayTeamSlug):
            form.add_error(
                None,
                f"{entry['pick']} is not one of the teams in {game.awayTeamName} at {game.homeTeamName}.",
            )
            return render_family_admin_picks(request, tenant_context, form, status=400)
        resolved.append((game, entry))

    # This page exists so a commissioner can always enter picks — including
    # after the lock (a member texted their picks in late). The lock is not
    # enforced here; the audit row records when a pick overrode it.
    week_games = list(get_manual_pick_games(pool, week))
    with transaction.atomic():
        for game, entry in resolved:
            lock_overridden, _reason = is_pick_locked_for_pool(game, pool, week_games=week_games)
            existing_pick = GamePicks.objects.select_for_update().filter(
                pool=pool,
                userID=str(target_user.id),
                pick_game_id=game.id,
            ).first()
            previous_pick = existing_pick.pick if existing_pick else None
            saved_pick = save_server_derived_pick(
                user=target_user,
                pool=pool,
                game=game,
                selected_pick=entry['pick'],
                tiebreaker_score=entry['tieBreakerScore'],
                tiebreaker_yards=entry['tieBreakerYards'],
            )
            FamilyAuditLog.objects.create(
                family=family,
                pool=pool,
                actor=request.user,
                action=FamilyAuditLog.Action.MANUAL_PICK_UPDATED,
                target_type='GamePicks',
                target_id=saved_pick.id,
                metadata={
                    **manual_pick_audit_metadata(
                        previous_pick=previous_pick,
                        new_pick=saved_pick.pick,
                        target_user=target_user,
                        game=game,
                        actor=request.user,
                    ),
                    'lock_overridden': lock_overridden,
                },
                **get_invite_audit_context(request),
            )

    count = len(resolved)
    messages.success(
        request,
        f"Saved {count} manual pick{'s' if count != 1 else ''} for {target_user.username}.",
    )
    return redirect(
        f"{reverse('family_pool_admin_picks', kwargs={'family_slug': family.slug, 'pool_slug': pool.slug})}"
        f"?week={week}&member={target_user.id}"
    )


@require_http_methods(["GET"])
def family_pool_admin_pick_user_picks(request, family_slug, pool_slug):
    tenant_context, denial = json_tenant_admin_context(request, family_slug, pool_slug)
    if denial is not None:
        return denial

    target_user_id = request.GET.get('target_user_id')
    selected_week = request.GET.get('week')
    if not target_user_id or not selected_week:
        return JsonResponse(
            {'success': False, 'error': 'missing_required_fields'},
            status=400,
        )
    week_form = forms.IntegerField(min_value=1, max_value=18)
    user_id_form = forms.IntegerField(min_value=1)
    try:
        target_user_id = user_id_form.clean(target_user_id)
        selected_week = str(week_form.clean(selected_week))
    except forms.ValidationError:
        return JsonResponse({'success': False, 'error': 'invalid_request'}, status=400)

    try:
        target_user = resolve_manual_pick_target_user(
            tenant_context.family,
            target_user_id,
        )
    except Http404:
        return JsonResponse({'success': False, 'error': 'not_found'}, status=404)

    picks = GamePicks.objects.filter(
        pool=tenant_context.pool,
        userID=str(target_user.id),
        gameseason=tenant_context.pool.season,
        competition=tenant_context.pool.competition,
        gameWeek=selected_week,
    )
    picks_data = {}
    for pick in picks:
        picks_data[str(pick.pick_game_id)] = {
            'pick': pick.pick,
            'tiebreaker_score': pick.tieBreakerScore,
            'tiebreaker_yards': pick.tieBreakerYards,
            'pick_id': pick.id,
        }

    return JsonResponse({
        'success': True,
        'target_user': {
            'id': target_user.id,
            'username': target_user.username,
        },
        'week': selected_week,
        'picks': picks_data,
    })


def build_invite_audit_metadata(invitation, *, source, replacement_for=None):
    metadata = {
        'source': source,
        'role': invitation.role,
        'recipient_email': invitation.recipient_email,
        'expires_at': invitation.expires_at.isoformat() if invitation.expires_at else None,
        'max_uses': invitation.max_uses,
        'use_count': invitation.use_count,
        'is_revoked': invitation.is_revoked,
    }
    if replacement_for is not None:
        metadata['replacement_for_invitation_id'] = replacement_for
    return metadata


def handle_targeted_invite_email_feedback(request, *, invitation, raw_code, email_configured):
    """Emits the create/replace feedback message and returns the raw invite
    link, or None when Resend is configured (the link is only a fallback for
    when it isn't - see GH #89)."""
    invite_link = request.build_absolute_uri(
        reverse('accept_invite_link', kwargs={'invite_code': raw_code})
    )
    if email_configured:
        transaction.on_commit(
            lambda: send_family_invitation_email(
                invitation=invitation,
                invite_link=invite_link,
                invite_code=raw_code,
            )
        )
        messages.success(
            request,
            f"Invite email will be sent to {invitation.recipient_email}.",
        )
        return None
    messages.warning(
        request,
        (
            f"Invite saved for {invitation.recipient_email}, but Resend is not "
            "configured yet so no email was sent. Use the invite link below."
        ),
    )
    return invite_link


def create_admin_invitation(
    *,
    family,
    pool,
    actor,
    role,
    recipient_email,
    expires_in_days,
    request,
    replacement_for=None,
    source='admin_invite_management',
):
    raw_code = generate_invite_code()
    invitation = FamilyInvitation.objects.create(
        family=family,
        pool=pool,
        code_hash=hash_invite_code(raw_code),
        recipient_email=recipient_email or None,
        role=role,
        expires_at=timezone.now() + timedelta(days=expires_in_days),
        max_uses=1,
        created_by=actor,
    )
    FamilyAuditLog.objects.create(
        family=family,
        pool=pool,
        actor=actor,
        action=FamilyAuditLog.Action.INVITATION_CREATED,
        target_type='FamilyInvitation',
        target_id=str(invitation.id),
        metadata=build_invite_audit_metadata(
            invitation,
            source=source,
            replacement_for=replacement_for,
        ),
        **get_invite_audit_context(request),
    )
    return invitation, raw_code


def render_family_admin_invites(request, tenant_context, form, *, invite_code=None, invite_link=None, status=200):
    family = tenant_context.family
    pool = tenant_context.pool
    invitations = (
        FamilyInvitation.objects.filter(family=family)
        .select_related('created_by', 'pool')
        .order_by('-created_at')[:50]
    )
    context = {
        'family': family,
        'pool': pool,
        'membership': tenant_context.membership,
        'gameseason': pool.season or get_season(),
        'form': form,
        'invitations': invitations,
        'invite_link': invite_link,
        'can_create_admin_invites': (
            tenant_context.membership.role == FamilyMembership.Role.OWNER
        ),
        'entries_locked': pool_entries_locked(pool),
    }
    return render(request, 'pickem/family_admin_invites.html', context, status=status)


@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin_invites(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    allowed_roles = get_invite_role_choices_for_membership(tenant_context.membership)
    # recipient_email is handled separately below (a batch submits multiple
    # values for that key), so it's excluded here and only role/expiry are
    # validated through the form.
    form_data = request.POST.copy() if request.POST else None
    if form_data is not None:
        form_data.pop('recipient_email', None)
    form = FamilyInviteCreateForm(
        form_data,
        allowed_roles=allowed_roles,
        initial={
            'role': FamilyMembership.Role.MEMBER,
            'expires_in_days': 14,
        },
    )

    if request.method == 'POST':
        if pool_entries_locked(tenant_context.pool):
            messages.error(
                request,
                "Entries are locked for this pool, so new invites can't be created.",
            )
            return render_family_admin_invites(request, tenant_context, form, status=400)

        if not form.is_valid():
            return render_family_admin_invites(
                request,
                tenant_context,
                form,
                status=400,
            )

        raw_emails = [e.strip().lower() for e in request.POST.getlist('recipient_email')]
        emails, seen = [], set()
        for e in raw_emails:
            if e and e not in seen:
                seen.add(e)
                emails.append(e)

        if not emails:
            messages.error(request, "Enter at least one email address to invite.")
            return render_family_admin_invites(request, tenant_context, form, status=400)

        role = form.cleaned_data['role']
        expires_in_days = form.cleaned_data['expires_in_days']

        created = []
        skipped_invalid = []
        with transaction.atomic():
            for email in emails:
                try:
                    validate_email(email)
                except DjangoValidationError:
                    skipped_invalid.append(email)
                    continue
                invitation, raw_code = create_admin_invitation(
                    family=tenant_context.family,
                    pool=tenant_context.pool,
                    actor=request.user,
                    role=role,
                    recipient_email=email,
                    expires_in_days=expires_in_days,
                    request=request,
                )
                created.append((invitation, raw_code))

        if not created:
            messages.error(
                request,
                (
                    "No invites created. Skipped invalid address(es): "
                    f"{', '.join(skipped_invalid)}."
                ),
            )
            return render_family_admin_invites(request, tenant_context, form, status=400)

        email_configured = resend_invite_email_is_configured()
        invite_links = {
            raw_code: handle_targeted_invite_email_feedback(
                request,
                invitation=invitation,
                raw_code=raw_code,
                email_configured=email_configured,
            )
            for invitation, raw_code in created
        }

        if len(created) == 1 and not skipped_invalid:
            _invitation, raw_code = created[0]
            invite_link = invite_links[raw_code]
            if invite_link:
                messages.success(request, "Invite created. Share the invite link now; it will not be shown again.")
            else:
                messages.success(request, "Invite created.")
            return render_family_admin_invites(
                request,
                tenant_context,
                form,
                invite_link=invite_link,
            )

        summary = f"Sent {len(created)} invite(s)."
        if skipped_invalid:
            summary += (
                f" Skipped {len(skipped_invalid)} invalid address(es): "
                f"{', '.join(skipped_invalid)}."
            )
        messages.success(request, summary)
        # Post/Redirect/Get: a batch shows no one-time link, so redirect to avoid
        # a refresh re-submitting the whole batch. (The single-invite path above
        # deliberately keeps render() to display the one-time invite link.)
        return redirect(
            'family_pool_admin_invites',
            family_slug=tenant_context.family.slug,
            pool_slug=tenant_context.pool.slug,
        )

    return render_family_admin_invites(request, tenant_context, form)


def revoke_admin_invitation(*, request, tenant_context, invitation):
    if not invitation.is_revoked:
        invitation.is_revoked = True
        invitation.save(update_fields=['is_revoked', 'updated_at'])
    FamilyAuditLog.objects.create(
        family=tenant_context.family,
        pool=tenant_context.pool,
        actor=request.user,
        action=FamilyAuditLog.Action.INVITATION_REVOKED,
        target_type='FamilyInvitation',
        target_id=str(invitation.id),
        metadata=build_invite_audit_metadata(
            invitation,
            source='admin_invite_management',
        ),
        **get_invite_audit_context(request),
    )


@require_http_methods(["POST"])
@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin_invite_revoke(request, family_slug, pool_slug, invitation_id):
    tenant_context = request.tenant_context

    with transaction.atomic():
        try:
            invitation = FamilyInvitation.objects.select_for_update().get(
                family=tenant_context.family,
                id=invitation_id,
            )
        except FamilyInvitation.DoesNotExist:
            raise Http404()
        revoke_admin_invitation(
            request=request,
            tenant_context=tenant_context,
            invitation=invitation,
        )

    messages.success(request, "Invite revoked.")
    return redirect(
        'family_pool_admin_invites',
        family_slug=tenant_context.family.slug,
        pool_slug=tenant_context.pool.slug,
    )


@require_http_methods(["POST"])
@family_member_required(minimum_role=FamilyMembership.Role.ADMIN)
def family_pool_admin_invite_replace(request, family_slug, pool_slug, invitation_id):
    tenant_context = request.tenant_context

    with transaction.atomic():
        try:
            old_invitation = FamilyInvitation.objects.select_for_update().get(
                family=tenant_context.family,
                id=invitation_id,
            )
        except FamilyInvitation.DoesNotExist:
            raise Http404()

        revoke_admin_invitation(
            request=request,
            tenant_context=tenant_context,
            invitation=old_invitation,
        )
        new_invitation, raw_code = create_admin_invitation(
            family=tenant_context.family,
            pool=tenant_context.pool,
            actor=request.user,
            role=old_invitation.role,
            recipient_email=old_invitation.recipient_email,
            expires_in_days=14,
            request=request,
            replacement_for=old_invitation.id,
        )

    allowed_roles = get_invite_role_choices_for_membership(tenant_context.membership)
    form = FamilyInviteCreateForm(
        allowed_roles=allowed_roles,
        initial={
            'role': FamilyMembership.Role.MEMBER,
            'expires_in_days': 14,
        },
    )
    invite_link = handle_targeted_invite_email_feedback(
        request,
        invitation=new_invitation,
        raw_code=raw_code,
        email_configured=resend_invite_email_is_configured(),
    )
    if invite_link:
        messages.success(request, "Invite replaced. Share the new invite link now.")
    else:
        messages.success(request, "Invite replaced.")
    return render_family_admin_invites(
        request,
        tenant_context,
        form,
        invite_link=invite_link,
    )


@require_http_methods(["POST"])
@family_member_required(minimum_role=FamilyMembership.Role.OWNER)
def family_pool_admin_member_update(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    form = FamilyMembershipUpdateForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid membership update.", status=400)

    family = tenant_context.family
    pool = tenant_context.pool
    new_role = form.cleaned_data['role']
    new_status = form.cleaned_data['status']

    with transaction.atomic():
        try:
            target_membership = (
                FamilyMembership.objects.select_for_update()
                .select_related('user')
                .get(
                    family=family,
                    id=form.cleaned_data['membership_id'],
                )
            )
        except FamilyMembership.DoesNotExist:
            raise Http404()

        previous_role = target_membership.role
        previous_status = target_membership.status
        losing_active_owner = (
            previous_role == FamilyMembership.Role.OWNER
            and previous_status == FamilyMembership.Status.ACTIVE
            and (
                new_role != FamilyMembership.Role.OWNER
                or new_status != FamilyMembership.Status.ACTIVE
            )
        )
        if losing_active_owner:
            active_owner_count = (
                FamilyMembership.objects.select_for_update()
                .filter(
                    family=family,
                    role=FamilyMembership.Role.OWNER,
                    status=FamilyMembership.Status.ACTIVE,
                )
                .count()
            )
            if active_owner_count <= 1:
                return HttpResponse(
                    "Cannot remove the last active owner.",
                    status=400,
                )

        if previous_role == new_role and previous_status == new_status:
            messages.info(request, "No member changes to save.")
            return redirect(
                'family_pool_admin_members',
                family_slug=family.slug,
                pool_slug=pool.slug,
            )

        target_membership.role = new_role
        target_membership.status = new_status
        target_membership.save(update_fields=['role', 'status', 'updated_at'])

        FamilyAuditLog.objects.create(
            family=family,
            pool=pool,
            actor=request.user,
            action=FamilyAuditLog.Action.MEMBERSHIP_UPDATED,
            target_type='FamilyMembership',
            target_id=str(target_membership.id),
            metadata=_membership_update_metadata(
                target_membership=target_membership,
                previous_role=previous_role,
                previous_status=previous_status,
                actor=request.user,
            ),
            **get_invite_audit_context(request),
        )

    messages.success(request, "Member updated.")
    return redirect(
        'family_pool_admin_members',
        family_slug=family.slug,
        pool_slug=pool.slug,
    )


def index(request):
    if request.user.is_authenticated:
        family_choices = get_family_pool_choices(request.user)
        if not family_choices:
            return redirect('onboarding')
        if len(family_choices) == 1 and family_choices[0]['url']:
            return redirect(family_choices[0]['url'])
        return redirect('family_picker')

    today = date.today()
    today_date = today.strftime("%Y-%m-%d")
    gameseason = get_season()
    
    # Get current week information
    try:
        current_week_obj = GameWeeks.objects.get(date=today_date)
        current_week = current_week_obj.weekNumber
        current_competition = current_week_obj.competition
    except GameWeeks.DoesNotExist:
        current_week = '1'
        current_competition = 'nfl'
    
    # Get season winner
    season_winner = userSeasonPoints.objects.filter(year_winner=True, gameseason=gameseason).first()
    
    # Get top 5 leaderboard
    top_players = userSeasonPoints.objects.filter(gameseason=gameseason).order_by('-total_points')[:5]
    
    # Get current week winner
    winner_object = f"week_{current_week}_winner"
    try:
        current_week_winner = userSeasonPoints.objects.filter(**{winner_object: True}, gameseason=gameseason).first()
    except FieldError:
        logger.warning("index(): no such week-winner field %r", winner_object)
        current_week_winner = None
    
    # Get current week games
    current_games = GamesAndScores.objects.filter(
        gameseason=gameseason,
        gameWeek=current_week,
        competition=current_competition
    ).count()

    # Get today's games (games happening on the current date)
    from datetime import datetime
    today_games = GamesAndScores.objects.filter(
        gameseason=gameseason,
        startTimestamp__date=today
    ).order_by('startTimestamp')

    # Get total players count
    total_players = User.objects.filter(is_active=True, is_superuser=False).count()
    
    # Get league statistics - only count picks for finished games
    finished_games = GamesAndScores.objects.filter(gameseason=gameseason, statusType='finished')
    finished_game_slugs = finished_games.values_list('slug', flat=True)
    total_picks = GamePicks.objects.filter(gameseason=gameseason, slug__in=finished_game_slugs).count()
    total_correct_picks = GamePicks.objects.filter(gameseason=gameseason, slug__in=finished_game_slugs, pick_correct=True).count()

    # Get week points data for the compact leaderboard
    week_picks = GamePicks.objects.filter(
        gameseason=gameseason,
        gameWeek=current_week,
        competition=current_competition
    )
    week_picks_count = week_picks.count()

    # Calculate week points (correct picks per user)
    week_points = GamePicks.objects.filter(
        gameseason=gameseason,
        gameWeek=current_week,
        competition=current_competition,
        pick_correct=True
    ).values('uid').annotate(wins=Coalesce(Count('uid'), 0)).order_by('-wins', '-uid')

    # Get list of users who have points
    users_with_week_points = week_points.values_list('uid', flat=True).distinct()

    # Get all players who submitted picks this week (for showing 0-point players)
    week_players = week_picks.values_list('uid', flat=True).distinct()

    # Build a lookup of user ID -> overall season rank (use both int and string keys for template compatibility)
    all_user_ranks = {}
    season_standings = userSeasonPoints.objects.filter(gameseason=gameseason).order_by('-total_points')
    for rank, player_points in enumerate(season_standings, 1):
        try:
            user_id = player_points.userID
            # Store with both int and string keys for template lookup compatibility
            all_user_ranks[int(user_id)] = rank
            all_user_ranks[str(user_id)] = rank
        except (ValueError, TypeError):
            continue

    # Calculate league accuracy
    league_accuracy = 0
    if total_picks > 0:
        league_accuracy = round((total_correct_picks / total_picks) * 100, 1)
    
    # Get recent week winners (last 3 weeks)
    recent_winners = []
    for week_num in range(max(1, int(current_week) - 2), int(current_week) + 1):
        winner_field = f"week_{week_num}_winner"
        try:
            winner = userSeasonPoints.objects.filter(**{winner_field: True}, gameseason=gameseason).first()
            if winner:
                recent_winners.append({
                    'week': week_num,
                    'winner': winner
                })
        except FieldError:
            logger.warning("index(): no such week-winner field %r", winner_field)
    
    # Check if user has submitted picks for current week
    user_has_picks = False
    user_picks_count = 0
    user_pick_status = 'pending'  # pending, partial, complete
    
    if request.user.is_authenticated:
        # Count total games for current week
        total_week_games = current_games
        
        # Count user's submitted picks for current week
        user_picks_count = GamePicks.objects.filter(
            gameseason=gameseason,
            gameWeek=current_week,
            competition=current_competition,
            userEmail=request.user.email
        ).count()
        
        # Determine pick status
        if user_picks_count == 0:
            user_pick_status = 'pending'
            user_has_picks = False
        elif user_picks_count < total_week_games:
            user_pick_status = 'partial'
            user_has_picks = False  # Not fully submitted
        else:
            user_pick_status = 'complete'
            user_has_picks = True  # Fully submitted
    
    template = loader.get_template('pickem/home.html')

    # Get message board posts for homepage (latest 13 - 3 visible + 10 more for scroll)
    message_posts = MessageBoardPost.objects.filter(is_active=True).order_by('-is_pinned', '-created_at')[:13]
    
    # Get user votes for these posts if authenticated
    user_votes = {}
    if request.user.is_authenticated:
        post_ids = [post.id for post in message_posts]
        votes = MessageBoardVote.objects.filter(user=request.user, post_id__in=post_ids)
        user_votes = {vote.post_id: vote.vote_type for vote in votes}
    
    # Message board forms
    post_form = MessageBoardPostForm()
    
    # Get user achievements data for badges
    user_achievements = {}
    user_rankings = {}
    
    # Get all users who have posted messages
    message_user_ids = set()
    for post in message_posts:
        message_user_ids.add(post.user.id)
    
    # Get current season standings for ranking badges
    try:
        current_season_points = userSeasonPoints.objects.filter(gameseason=gameseason).order_by('-total_points')
        for rank, player_points in enumerate(current_season_points, 1):
            try:
                user_id = int(player_points.userID)
                if user_id in message_user_ids:
                    user_rankings[user_id] = {
                        'rank': rank,
                        'total_points': player_points.total_points or 0,
                        'is_season_winner': player_points.year_winner,
                    }
                    
                    # Check if they won any weeks this season
                    weekly_wins = []
                    for week in range(1, 19):  # NFL has up to 18 weeks
                        winner_field = f"week_{week}_winner"
                        if hasattr(player_points, winner_field) and getattr(player_points, winner_field):
                            weekly_wins.append(week)
                    user_rankings[user_id]['weekly_wins'] = weekly_wins
            except (ValueError, TypeError):
                # Skip if userID can't be converted to int
                continue
    except Exception:
        # If there's any error with season points, just skip rankings
        pass
    
    # Get user stats for achievement badges
    for user_id in message_user_ids:
        # Global all-time badges come from the pool-null row; per-pool rows
        # (from a superadmin pool recompute) must not shadow it.
        user_stats = userStats.objects.filter(
            userID=str(user_id), pool__isnull=True,
        ).first()
        if user_stats:
            user_achievements[user_id] = {
                'perfect_weeks_season': user_stats.perfectWeeksSeason or 0,
                'perfect_weeks_total': user_stats.perfectWeeksTotal or 0,
                'seasons_won': user_stats.seasonsWon or 0,
                'weeks_won_season': user_stats.weeksWonSeason or 0,
                'weeks_won_total': user_stats.weeksWonTotal or 0,
                'pick_percent_season': user_stats.pickPercentSeason or 0,
                'pick_percent_total': user_stats.pickPercentTotal or 0,
            }
    
    context = {
        'season_winner': season_winner,
        'current_week': current_week,
        'current_competition': current_competition,
        'top_players': top_players,
        'current_week_winner': current_week_winner,
        'current_games': current_games,
        'today_games': today_games,
        'total_players': total_players,
        'total_picks': total_picks,
        'total_correct_picks': total_correct_picks,
        'league_accuracy': league_accuracy,
        'recent_winners': recent_winners,
        'user_has_picks': user_has_picks,
        'user_picks_count': user_picks_count,
        'user_pick_status': user_pick_status,
        'gameseason': gameseason,
        # Week points data for compact leaderboard
        'week_points': week_points,
        'users_with_week_points': users_with_week_points,
        'week_players': week_players,
        'show_week_points': week_picks_count > 0,
        'all_user_ranks': all_user_ranks,
        # Message board data
        'message_posts': message_posts,
        'user_votes': user_votes,
        'post_form': post_form,
        'user_achievements': user_achievements,
        'user_rankings': user_rankings,
    }
    return HttpResponse(template.render(context, request))


def public_home(request):
    return render(request, 'pickem/home.html', {'gameseason': get_season()})


def public_info(request, page):
    """Render the public information pages without requiring a league login."""
    pages = {
        'about': {
            'title': "About Family Pick'em",
            'eyebrow': 'About Family Pick\'em',
            'heading': 'A better home for family football rivalries.',
            'intro': "Family Pick'em brings the picks, scores, standings, and banter into one private place—so game day feels like a shared ritual instead of a spreadsheet and a frantic group chat.",
        },
        'terms': {
            'title': 'Terms of Use',
            'eyebrow': 'Terms of Use',
            'heading': 'Simple rules for using Family Pick\'em.',
            'intro': 'These terms explain the expectations for everyone who uses Family Pick\'em.',
        },
        'privacy': {
            'title': 'Privacy Policy',
            'eyebrow': 'Privacy Policy',
            'heading': 'Your league should stay your league.',
            'intro': 'This page explains what information Family Pick\'em uses to run private pools and how it is handled.',
        },
        'contact': {
            'title': 'Contact Family Pick\'em',
            'eyebrow': 'Contact',
            'heading': 'Need a hand with Family Pick\'em?',
            'intro': 'For a pool-specific question, your commissioner is usually the fastest person to help. For a site or account question, reach the Family Pick\'em team below.',
        },
    }
    page_context = pages.get(page)
    if page_context is None:
        raise Http404('Public page not found')

    return render(request, 'pickem/public_info.html', {
        'page': page,
        'contact_email': 'familypickem@gmail.com',
        **page_context,
    })


def global_leaderboard(request):
    """Public site-wide leaderboard across every pool for the current season.

    Ranked on correct picks, NOT points: pools use different scoring, so summed
    points are not comparable between them, and a player in two pools would
    have one game counted twice. correctPickTotalSeason on the pool-null
    userStats row counts distinct games, so it is comparable everywhere.

    Ranks players across the whole site: a player's points are summed across
    all pools they play in, so this answers "who's the best picker anywhere",
    not just within one family. Accuracy and weeks-won are blended the same way
    from their per-pool userStats rows.
    """
    season = get_season()
    season_str = str(season).zfill(4)
    season_display = (
        f"20{season_str[:2]}-20{season_str[2:]}" if len(season_str) == 4 else season_str
    )

    User = get_user_model()
    season_pools = Pool.objects.filter(season=season, status=Pool.Status.ACTIVE)
    competitor_ids = {
        str(uid)
        for uid in FamilyMembership.objects.filter(
            family__pools__in=season_pools,
            status=FamilyMembership.Status.ACTIVE,
            user__is_active=True,
            user__is_superuser=False,
            user__socialaccount__provider='google',
        ).values_list('user_id', flat=True).distinct()
    }

    # Blend every pool: total points + number of leagues per player this season.
    points_rows = {
        str(row['userID']): row
        for row in (
            userSeasonPoints.objects.filter(gameseason=season)
            .values('userID')
            .annotate(
                leagues=Count('pool', distinct=True),
            )
        )
        if row['userID']
    }

    # Accuracy + weeks won, blended across the player's pools. The pool-null row
    # already IS that all-pools aggregate; summing per-pool rows in alongside it
    # would double-count, so restrict to the global rows.
    stats_by_user = {}
    for row in (
        userStats.objects.filter(pool__isnull=True).values('userID').annotate(
            correct=Coalesce(Sum('correctPickTotalSeason'), 0),
            total=Coalesce(Sum('totalPicksSeason'), 0),
            weeks_won=Coalesce(Sum('weeksWonSeason'), 0),
            perfect_weeks=Coalesce(Sum('perfectWeeksSeason'), 0),
        )
    ):
        if row['userID']:
            stats_by_user[str(row['userID'])] = row

    # Reigning champions: anyone flagged year_winner for the immediately prior
    # season. YYZZ increments by 101 per year (both the start and end year rise
    # by one), so last season is this one minus 101.
    prev_season = season - 101
    prev_champion_ids = {
        str(uid)
        for uid in userSeasonPoints.objects.filter(
            year_winner=True, gameseason=prev_season
        ).values_list('userID', flat=True)
        if uid
    }

    entries = []
    for uid in sorted(competitor_ids, key=int):
        row = points_rows.get(uid, {})
        s = stats_by_user.get(uid, {})
        correct = s.get('correct') or 0
        total = s.get('total') or 0
        accuracy = round((correct / total) * 100) if total else None
        entries.append({
            'userID': uid,
            # No 'points': cross-pool totals are not comparable when pools use
            # different scoring, and exposing them invites reading the table as
            # a points ranking, which is exactly the confusion this removes.
            'leagues': row.get('leagues') or 0,
            'weeks_won': s.get('weeks_won') or 0,
            'perfect_weeks': s.get('perfect_weeks') or 0,
            'prev_champion': uid in prev_champion_ids,
            'correct': correct,
            'accuracy': accuracy,
        })

    # Hide abandoned entries — players with zero correct picks are almost always
    # signups who never played. But before any game is scored *everyone* is at
    # zero, so only prune once the season is under way; otherwise the board would
    # be empty in the preseason. Capture the full competitor count first so the
    # "Players" hero stat still reflects real participation, not the pruned list.
    total_competitors = len(entries)
    season_started = any(e['correct'] for e in entries)
    if season_started:
        entries = [e for e in entries if e['correct'] > 0]

    # Rank on CORRECT PICKS, not points. Points are summed across pools whose
    # scoring schemes differ -- a pool paying 10 per win buried everyone else --
    # and they double-count a player in two pools who picked one game right.
    # correctPickTotalSeason is already de-duplicated by distinct game for the
    # pool-null row (see update_stats), so it is comparable across every pool.
    # Accuracy then weeks won break ties; userID only stabilizes display order
    # and is NOT a ranking signal, so genuinely tied players share a rank.
    entries.sort(
        key=lambda e: (
            -e['correct'], -(e['accuracy'] or 0), -e['weeks_won'], e['userID']
        )
    )

    def rank_key(e):
        return (e['correct'], e['accuracy'] or 0, e['weeks_won'])

    previous_key = None
    for i, e in enumerate(entries, 1):
        current_key = rank_key(e)
        if current_key != previous_key:
            current_rank = i
            previous_key = current_key
        e['rank'] = current_rank

    usernames, avatars = build_user_display_maps([e['userID'] for e in entries])

    # Before any games are scored every player is tied at 0 — a gold/silver/
    # bronze podium would be meaningless, so only show it once real results exist.
    has_scores = any(e['correct'] for e in entries)

    context = {
        'gameseason': season,
        'season_display': season_display,
        'entries': entries,
        'usernames': usernames,
        'avatars': avatars,
        'has_scores': has_scores,
        'total_players': total_competitors,
        'total_leagues': season_pools.count(),
    }
    return render(request, 'pickem/global_leaderboard.html', context)


def standings(request):
    if request.user.is_authenticated:
        return redirect_to_default_pool_route(request, 'family_pool_standings')
    return render_standings_page(request)


@family_member_required
def tenant_standings(request, family_slug, pool_slug):
    return render_standings_page(request, tenant_context=request.tenant_context)


def render_standings_page(request, *, tenant_context=None):
    # Each season is its own Pool within a family, and userSeasonPoints rows are
    # pool-scoped. So a single pool's standings page only ever holds one season
    # of data — to view a past season we must read that season's sibling pool in
    # the same family, and the dropdown must only offer seasons the family
    # actually played. (Filtering the current pool by a past season is the bug
    # that made the season switcher show an empty leaderboard.)
    target_pool = None
    if tenant_context:
        family = tenant_context.family
        family_pools = list(Pool.objects.filter(family=family).order_by('-season'))

        available_seasons = []
        seen = set()
        for p in family_pools:
            if p.season not in seen:
                seen.add(p.season)
                available_seasons.append(p.season)
        all_seasons = available_seasons

        default_season = tenant_context.pool.season
        selected_season = str(request.GET.get('season', default_season))

        # Resolve which pool holds the selected season for this family.
        target_pool = tenant_context.pool
        if str(target_pool.season) != selected_season:
            sibling = next(
                (p for p in family_pools if str(p.season) == selected_season),
                None,
            )
            if sibling is not None:
                target_pool = sibling
    else:
        all_seasons = list(
            GamesAndScores.objects.values_list('gameseason', flat=True)
            .distinct().order_by('-gameseason')
        )
        default_season = get_season()
        selected_season = str(request.GET.get('season', default_season))

    # Filter player points based on the selected season / resolved pool
    player_points = userSeasonPoints.objects.filter(gameseason=selected_season)
    if tenant_context:
        player_points = player_points.filter(pool=target_pool)
    player_points = player_points.order_by('-total_points', 'userID')

    # Before any game has been scored this season everyone is even, so we hide
    # numbered positions and show a neutral marker instead of implying a rank.
    # Scope to the pool's competition so this matches the lobby's flag exactly.
    season_started_qs = GamesAndScores.objects.filter(
        gameseason=selected_season,
        gameScored=True,
    )
    if tenant_context:
        season_started_qs = season_started_qs.filter(
            competition=target_pool.competition
        )
    season_has_started = season_started_qs.exists()

    # Get season winner for the selected season
    season_winner_qs = userSeasonPoints.objects.filter(
        year_winner=True,
        gameseason=selected_season,
    )
    if tenant_context:
        season_winner_qs = season_winner_qs.filter(pool=target_pool)
    season_winner = season_winner_qs.order_by('-total_points', 'userID').first()

    weekly_winners = {}
    for week_num in range(1, 19):
        winner_field = f"week_{week_num}_winner"
        winner_qs = userSeasonPoints.objects.filter(
            gameseason=selected_season,
            **{winner_field: True},
        )
        if tenant_context:
            winner_qs = winner_qs.filter(pool=target_pool)
        weekly_winners[week_num] = list(winner_qs.order_by('-total_points', 'userID'))
    
    # Format seasons for the dropdown
    formatted_seasons = []
    for season in all_seasons:
        if season:
            start_year = 2000 + int(str(season)[:2])
            end_year = start_year + 1
            formatted_seasons.append({
                'value': str(season),
                'display': f"{start_year}-{end_year}"
            })

    # Human-readable version of the selected season for the header chip,
    # matching the dropdown labels (e.g. "2026-2027" instead of "2627").
    selected_season_display = next(
        (s['display'] for s in formatted_seasons if s['value'] == selected_season),
        selected_season,
    )

    User = get_user_model()
    if tenant_context:
        member_user_ids = FamilyMembership.objects.filter(
            family=tenant_context.family,
            status=FamilyMembership.Status.ACTIVE,
            user__is_active=True,
        ).values_list('user_id', flat=True)
        players = User.objects.filter(id__in=member_user_ids, is_active=True)
    else:
        players = User.objects.filter(is_active=True)

    # One batched lookup for every name/avatar the template needs, instead of
    # the per-row safe_username/lookupavatar filter queries.
    # Ranks come from the view, not forloop.counter: positional numbering
    # cannot express a tie (eight players on the same total must all read #1),
    # and the hero badge already reads the stored rank -- computing a second,
    # different number here is what made the pages disagree.
    player_points = list(player_points)
    _ranks = season_rank_map(player_points)
    for entry in player_points:
        entry.display_rank = _ranks.get(str(entry.userID))

    # Detailed-breakdown badges (mirror the lobby/leaderboard rows): weeks won
    # this season, perfect weeks (pool-scoped, complete weeks only), and last
    # season's champion. Non-tenant (cross-pool) view has no single pool to
    # scope perfect weeks / prior champion to, so it shows weeks-won only.
    pool_stats = {}
    perfect_by_uid = {}
    prev_champion_ids = set()
    seasons_won_by_uid = {}
    if tenant_context and str(selected_season).isdigit():
        season_int = int(selected_season)
        pool_stats = build_pool_standings_stats(
            target_pool, season_int, target_pool.competition
        )
        perfect_by_uid = {
            uid: stat.get('perfect_weeks', 0) for uid, stat in pool_stats.items()
        }
        prev_champion_ids = {
            str(uid)
            for uid in userSeasonPoints.objects.filter(
                pool__family=tenant_context.family,
                gameseason=season_int - 101,
                year_winner=True,
            ).values_list('userID', flat=True)
            if uid
        }
        # Seasons won across this family's history. Read from userSeasonPoints
        # (the same source prev_champion_ids uses) rather than
        # userStats.seasonsWon, which the scheduled pipeline does not reliably
        # write per-pool -- the reason build_pool_standings_stats exists.
        for uid in userSeasonPoints.objects.filter(
            pool__family=tenant_context.family, year_winner=True,
        ).values_list('userID', flat=True):
            if uid:
                seasons_won_by_uid[str(uid)] = seasons_won_by_uid.get(str(uid), 0) + 1

    # Tenant-only: the non-tenant branch spans every pool in the install, so it
    # must never carry personal details -- the same rule first_names follows.
    profile_map = (
        build_user_profile_map([e.userID for e in player_points])
        if tenant_context else {}
    )
    for entry in player_points:
        uid = str(entry.userID)
        entry.weeks_won = sum(
            1 for i in range(1, 19) if getattr(entry, f'week_{i}_winner', False)
        )
        entry.perfect_weeks = perfect_by_uid.get(uid, 0)
        entry.prev_champion = uid in prev_champion_ids
        entry.seasons_won = seasons_won_by_uid.get(uid, 0)

        stat = pool_stats.get(uid, {})
        entry.accuracy = stat.get('accuracy')
        entry.correct_picks = stat.get('correct', 0)
        series = stat.get('weekly_accuracy', [])
        entry.total_picks = sum(s['total'] for s in series)
        entry.sparkline = sparkline_points(series)
        entry.sparkline_area = sparkline_area(series)
        entry.sparkline_end = sparkline_end_point(series)
        entry.sparkline_ticks = sparkline_ticks(series)
        entry.sparkline_avg = sparkline_average(stat.get('accuracy'))
        if series:
            entry.sparkline_label = (
                f"Weekly accuracy, week {series[0]['week']} to "
                f"week {series[-1]['week']}: {stat.get('accuracy')}% overall"
            )
        else:
            entry.sparkline_label = "No weekly accuracy yet"

        # Best single week, straight off the row -- no query.
        best_points, best_week = None, None
        for i in range(1, 19):
            points = getattr(entry, f'week_{i}_points', None)
            if points is not None and (best_points is None or points > best_points):
                best_points, best_week = points, i
        entry.best_week_points = best_points
        entry.best_week_number = best_week

        # Podium accent for the breakdown card's background wash. Colour here
        # carries rank rather than decoration -- everyone else gets a neutral
        # tint so the top three read as the exception.
        entry.accent = {1: 'gold', 2: 'silver', 3: 'bronze'}.get(
            entry.display_rank
        ) if season_has_started else None

        profile = profile_map.get(uid, {})
        entry.tagline = profile.get('tagline')
        entry.favorite_team = profile.get('team')

    display_ids = [entry.userID for entry in player_points]
    for winners in weekly_winners.values():
        display_ids.extend(winner.userID for winner in winners)
    if season_winner:
        display_ids.append(season_winner.userID)
    usernames, avatars = build_user_display_maps(display_ids)
    # Real names are for fellow league members only. The non-tenant branch of
    # this page spans every pool, so it must never carry them -- today the
    # middleware blocks that branch (it redirects anonymous users to login and
    # authenticated ones to their own pool), but one config change should not
    # be all that stands between a roster and a name leak.
    first_names = build_first_name_map(display_ids) if tenant_context else {}

    context = {
        'players': players,
        'usernames': usernames,
        'first_names': first_names,
        'avatars': avatars,
        'player_points': player_points,
        'season_has_started': season_has_started,
        'season_winner': season_winner,
        'weekly_winners': weekly_winners,
        'all_seasons': formatted_seasons,
        'selected_season': selected_season,
        'selected_season_display': selected_season_display,
        'gameseason': selected_season,
        'family': tenant_context.family if tenant_context else None,
        'pool': tenant_context.pool if tenant_context else None,
        'membership': tenant_context.membership if tenant_context else None,
        'is_tenant_page': tenant_context is not None,
        'sparkline_width': SPARKLINE_WIDTH,
        'sparkline_height': SPARKLINE_HEIGHT,
    }
    return render(request, 'pickem/standings.html', context)


def rules(request):
    if request.user.is_authenticated:
        return redirect_to_default_pool_route(request, 'family_pool_rules')
    return render_rules_page(request)


@family_member_required
def tenant_rules(request, family_slug, pool_slug):
    return render_rules_page(request, tenant_context=request.tenant_context)


def render_rules_page(request, *, tenant_context=None):
    gameseason = tenant_context.pool.season if tenant_context else get_season()
    pool_settings = None
    if tenant_context:
        try:
            pool_settings = tenant_context.pool.settings
        except PoolSettings.DoesNotExist:
            pool_settings = None
    if pool_settings is None:
        # Unsaved instance -> model defaults, so the rules page can always
        # render values (public page shows the default rule set).
        pool_settings = PoolSettings()

    context = {
        'gameseason': gameseason,
        'family': tenant_context.family if tenant_context else None,
        'pool': tenant_context.pool if tenant_context else None,
        'membership': tenant_context.membership if tenant_context else None,
        'pool_settings': pool_settings,
        'is_tenant_page': tenant_context is not None,
    }
    return render(request, 'pickem/rules.html', context)


def scores(request):
    if request.user.is_authenticated:
        return redirect_to_default_pool_route(request, 'family_pool_scores')
    return render_scores_page(request)


@family_member_required
def tenant_scores(request, family_slug, pool_slug):
    return render_scores_page(request, tenant_context=request.tenant_context)


def render_scores_page(request, *, tenant_context=None, competition=None, gameseason=None, week=None):
    # The week lands in "week_{}_winner"/"week_{}_points" field names; the URL
    # regex only bounds it to digits, so an out-of-range value would raise
    # FieldError (a 500). 404 anything outside the real 1-18 range.
    if week is not None:
        try:
            week_number = int(week)
        except (TypeError, ValueError):
            raise Http404("Invalid week") from None
        if not 1 <= week_number <= 18:
            raise Http404("Invalid week")
        # Normalize: a zero-padded URL segment ("007") passes the range check
        # above but must not survive as the literal string past this point,
        # or it still builds a bad "week_007_winner" field name below.
        week = week_number
    today = date.today()
    today_date = today.strftime("%Y-%m-%d")
    gameseason = gameseason or (tenant_context.pool.season if tenant_context else get_season())

    # Track if we're defaulting to week 1 (before season starts)
    is_default_week = False
    if week is None:
        try:
            week_obj = GameWeeks.objects.get(date=today_date)
            game_week = str(week_obj.weekNumber)
            game_competition = week_obj.competition
        except GameWeeks.DoesNotExist:
            game_week = '1'
            game_competition = 'nfl'
            is_default_week = True
    else:
        game_week = str(week)
        game_competition = 'nfl-preseason' if str(competition) == '0' else 'nfl'
    if tenant_context and week is None:
        game_competition = tenant_context.pool.competition
    
    game_list = GamesAndScores.objects.filter(gameseason=gameseason, gameWeek=game_week, competition=game_competition)

    game_days = game_list.values_list('startTimestamp', flat=True).distinct()
    
    picks = GamePicks.objects.filter(gameseason=gameseason, gameWeek=game_week, competition=game_competition)
    if tenant_context:
        picks = picks.filter(pool=tenant_context.pool)
    picks_total = picks.count()

    points = GamePicks.objects.filter(
        gameseason=gameseason,
        gameWeek=game_week,
        competition=game_competition,
        pick_correct=True,
    )
    if tenant_context:
        points = points.filter(pool=tenant_context.pool)
    points_total = points.count()

    user_points = list(
        points.values('uid').annotate(wins=Coalesce(Count('uid'), 0))
    )
    # "Week Points" must reflect each pool's scoring, not a raw correct-pick
    # count: a pool paying 10 per correct pick should show 100 for 10 right, not
    # 10. On a tenant (single-pool) page read the authoritative per-pool
    # week_N_points from userSeasonPoints (which already folds in tie_points and
    # matches standings exactly); the public cross-pool page has no single
    # scoring scheme, so it falls back to the correct-pick count.
    weighted_by_uid = {}
    if tenant_context and str(game_week).isdigit():
        week_points_field = f"week_{game_week}_points"
        for userid_val, wk_points in userSeasonPoints.objects.filter(
            pool=tenant_context.pool, gameseason=gameseason
        ).values_list('userID', week_points_field):
            if str(userid_val).isdigit():
                weighted_by_uid[int(userid_val)] = wk_points or 0
    # The week's tiebreaker winner (once the week is scored) is elevated to sole
    # rank 1; everyone else is competition-ranked by points, so a points tie
    # below the winner shares a rank (winner = 1, the rest of a 12-pt tie = 2).
    # Before a winner is crowned there's no elevation and tied leaders share
    # rank 1. On the public cross-pool page there's no single winner, so the
    # set is empty and it degrades to plain points competition ranking.
    week_winner_uids = set()
    if str(game_week).isdigit():
        winner_field = f"week_{game_week}_winner"
        winner_rows = userSeasonPoints.objects.filter(
            **{winner_field: True}, gameseason=gameseason
        )
        if tenant_context:
            winner_rows = winner_rows.filter(pool=tenant_context.pool)
        for uid_val in winner_rows.values_list('userID', flat=True):
            if str(uid_val).isdigit():
                week_winner_uids.add(int(uid_val))

    for entry in user_points:
        entry['points'] = (
            weighted_by_uid.get(entry['uid'], entry['wins'])
            if tenant_context else entry['wins']
        )
        entry['is_winner'] = entry['uid'] in week_winner_uids
    # Order by (points, winner) desc so the winner leads their points tier, then
    # correct count / uid for a stable order within a tie.
    user_points.sort(key=lambda e: (
        -(e['points'] or 0), -(1 if e['is_winner'] else 0),
        -(e['wins'] or 0), -(e['uid'] or 0),
    ))
    # Competition ranking keyed on (points, winner): the winner's tier is unique
    # so they take rank 1 alone and the next points tier starts at 2 (ties within
    # it share it). Replaces the template's old forloop.counter, which numbered
    # rows 1..N and mislabelled/mis-highlighted point ties.
    for rank, entry in competition_ranks(
        user_points, lambda e: ((e['points'] or 0), 1 if e['is_winner'] else 0)
    ):
        entry['rank'] = rank
    users_w_points = {e['uid'] for e in user_points}
    
    players = GamePicks.objects.filter(gameseason=gameseason, gameWeek=game_week, competition=game_competition)
    if tenant_context:
        players = players.filter(pool=tenant_context.pool)
    players_names = players.values_list('uid', flat=True).distinct()
    if tenant_context:
        # Family membership defines the roster; a member who happens to be a
        # site superuser (e.g. the webmaster) still plays in their own pool.
        players_ids_qs = User.objects.filter(
            is_active=True,
            id__in=FamilyMembership.objects.filter(
                family=tenant_context.family,
                status=FamilyMembership.Status.ACTIVE,
                user__is_active=True,
            ).values_list('user_id', flat=True),
        )
    else:
        players_ids_qs = User.objects.filter(is_active=True, is_superuser=False)
    players_ids = players_ids_qs.values_list('id', flat=True).distinct()

    # Set of "{user_id}-{game_id}" keys that actually have a pick, so the
    # scores template can flag missing picks with one query instead of the
    # per-cell lookuppick filter — which searched GamePicks by a bare
    # "{user}-{game}" id and never matched the real pool-scoped pick ids
    # ("{pool}-{user}-{game}"), marking everyone as missing.
    picked_keys = set()
    for uid_val, userid_val, game_id_val in picks.values_list('uid', 'userID', 'pick_game_id'):
        key_uid = uid_val
        if not key_uid and str(userid_val).isdigit():
            key_uid = int(userid_val)
        if key_uid:
            picked_keys.add(f"{key_uid}-{game_id_val}")

    wins_losses = Teams.objects.filter(gameseason=gameseason)

    winner_object = "week_{}_winner".format(game_week)
    week_winner = userSeasonPoints.objects.filter(**{winner_object: True}, gameseason=gameseason)
    if tenant_context:
        week_winner = week_winner.filter(pool=tenant_context.pool)
    week_winner = list(week_winner.distinct())

    # Enrich the winner card: their weighted week points, correct picks that
    # week, and whether it was a perfect week (every scored game right).
    if week_winner and str(game_week).isdigit():
        from pickem_api.weekly_winners import week_is_complete
        week_points_field = f"week_{game_week}_points"
        # A perfect week requires every game in the week to be final + graded;
        # until then scored_count is only "games played so far", so force
        # is_perfect False for an incomplete week rather than comparing to it.
        week_complete = week_is_complete(gameseason, game_week, game_competition)
        scored_count = game_list.filter(gameScored=True).count()
        week_bonus_field = f"week_{game_week}_bonus"
        for winner in week_winner:
            # week_N_points is pick points only; the pool's winner bonus lives
            # in week_N_bonus, so the card's PTS folds it in.
            winner.week_points_value = (
                (getattr(winner, week_points_field, 0) or 0)
                + (getattr(winner, week_bonus_field, 0) or 0)
            )
            # Scope to the pool this winner actually won in (winner.pool_id) so
            # the count stays pool-correct even on the public, cross-pool page
            # where week_winner spans one row per pool.
            correct = (
                GamePicks.objects.filter(
                    gameseason=gameseason, gameWeek=game_week, userID=str(winner.userID),
                    pool_id=winner.pool_id, auto_pick=False, pick_correct=True,
                )
                .values('pick_game_id').distinct().count()
            )
            winner.correct_count = correct
            winner.is_perfect = week_complete and bool(scored_count) and correct == scored_count

    # TODO: Give zero points to users that didn't win yet
    user_weekly_stats = {}
    if request.user.is_authenticated:
        total_games_in_week = game_list.count()
        user_picks = current_user_picks(picks, request.user)

        # Base accuracy on picks made for games that are finished
        finished_games_slugs = game_list.filter(statusType='finished').values_list('slug', flat=True)
        user_picks_for_finished_games = user_picks.filter(slug__in=finished_games_slugs)
        total_graded_picks = user_picks_for_finished_games.count()
        correct_graded_picks = user_picks_for_finished_games.filter(pick_correct=True).count()

        accuracy = 0
        if total_graded_picks > 0:
            accuracy = round((correct_graded_picks / total_graded_picks) * 100, 1)

        # Get weekly points
        points_field = f"week_{game_week}_points"
        weekly_points = 0
        try:
            user_points_lookup = userSeasonPoints.objects.filter(
                userID=str(request.user.id),
                gameseason=gameseason,
            )
            if tenant_context:
                user_points_lookup = user_points_lookup.filter(pool=tenant_context.pool)
            user_points_obj = user_points_lookup.get()
            weekly_points = getattr(user_points_obj, points_field, 0)
        except userSeasonPoints.DoesNotExist:
            weekly_points = 0 # User may not have an entry yet
        
        user_weekly_stats = {
            'total_games_in_week': total_games_in_week,
            'correct_picks': correct_graded_picks, # show correct picks out of finished games
            'total_graded_picks': total_graded_picks,
            'accuracy': accuracy,
            'weekly_points': weekly_points if weekly_points is not None else 0,
        }

    # Sideline's recap is pool-scoped and keyed by week, so it's only ever
    # shown on tenant pages -- there's no pool to look it up against on the
    # public (non-tenant) scores view.
    week_recap = None
    if tenant_context and str(game_week).isdigit():
        week_recap = (
            FamilyPublication.objects.filter(
                pool=tenant_context.pool,
                source=FamilyPublication.Source.AI_WEEKLY_SUMMARY,
                season=gameseason,
                week=int(game_week),
                is_published=True,
            )
            .select_related('author')
            .first()
        )

    # Every name/avatar the page shows (winner cards, Week Points, missing
    # picks, per-game pick chips), resolved in two queries. The per-row
    # lookupname/lookupavatar filters this replaces ran ~3 queries per chip,
    # 200+ per render (Sentry N+1 PYTHON-DJANGO-T / -10).
    players_ids = list(players_ids)
    display_ids = set(players_ids)
    display_ids.update(e['uid'] for e in user_points)
    display_ids.update(w.userID for w in week_winner)
    display_ids.update(picks.values_list('uid', flat=True).distinct())
    usernames, avatars = build_user_display_maps(display_ids)
    # The helper keys on str (userID CharFields); uid fields are ints, so
    # mirror each entry under its int key for the template's |lookup.
    usernames.update({int(k): v for k, v in list(usernames.items()) if k.isdigit()})
    avatars.update({int(k): v for k, v in list(avatars.items()) if k.isdigit()})

    template = loader.get_template('pickem/scores.html')

    context = {
        'usernames': usernames,
        'avatars': avatars,
        'game_list': game_list,
        'game_days': game_days,
        'competition': game_competition,
        'wins_losses': wins_losses,
        'picks': picks,
        'week': game_week,
        'user_points': user_points,
        # Gates the gold "winner" styling in the Week Points list: until the
        # week is decided and a winner is crowned there's no winner, so a
        # mid-week points tie (e.g. 8 people 1/1 after the only game played)
        # must not light everyone up as rank-1 winners.
        'week_has_winner': bool(week_winner_uids),
        'users_w_points': users_w_points,
        'players_names': players_names,
        'players_ids': players_ids,
        'picked_keys': picked_keys,
        'week_winner': week_winner,
        'current_week': game_week,
        'points_total': points_total,
        'show_week_stats_sidebar': picks_total > 0 or bool(players_ids),
        # Once the whole week is final there's nothing live to focus on, so
        # every kickoff block opens by default (overrides the per-block
        # stale-final collapse).
        'week_all_final': (
            game_list.exists()
            and not game_list.exclude(statusType='finished').exists()
        ),
        'game_weeks': range(1,19),
        'gameseason': gameseason,
        'user_weekly_stats': user_weekly_stats,
        'is_default_week': is_default_week,
        'week_recap': week_recap,
        'family': tenant_context.family if tenant_context else None,
        'pool': tenant_context.pool if tenant_context else None,
        'membership': tenant_context.membership if tenant_context else None,
        'is_tenant_page': tenant_context is not None,
    }
    return HttpResponse(template.render(context, request))


@family_member_required
def tenant_players(request, family_slug, pool_slug):
    tenant_context = request.tenant_context
    member_user_ids = FamilyMembership.objects.filter(
        family=tenant_context.family,
        status=FamilyMembership.Status.ACTIVE,
        user__is_active=True,
    ).values_list('user_id', flat=True)
    players = (
        User.objects.filter(id__in=member_user_ids, is_active=True)
        .order_by('username')
    )
    standings = {
        points.userID: points
        for points in userSeasonPoints.objects.filter(
            pool=tenant_context.pool,
            gameseason=tenant_context.pool.season,
            userID__in=[str(user_id) for user_id in member_user_ids],
        )
    }
    context = {
        'family': tenant_context.family,
        'pool': tenant_context.pool,
        'membership': tenant_context.membership,
        'players': players,
        'standings_by_user_id': standings,
        'gameseason': tenant_context.pool.season,
    }
    return render(request, 'pickem/players.html', context)

def scores_long(request, competition, gameseason, week):
    if request.user.is_authenticated:
        return redirect_to_default_pool_route(
            request,
            'family_pool_scores_long',
            competition=competition,
            gameseason=gameseason,
            week=week,
        )
    return render_scores_page(
        request,
        competition=competition,
        gameseason=gameseason,
        week=week,
    )


@family_member_required
def tenant_scores_long(request, family_slug, pool_slug, competition, gameseason, week):
    return render_scores_page(
        request,
        tenant_context=request.tenant_context,
        competition=competition,
        gameseason=gameseason,
        week=week,
    )


def legacy_scores_long_unused(request, competition, gameseason, week):
    if competition == '0':
        competition_name='nfl-preseason'
    else:
        competition_name='nfl'

    game_list = GamesAndScores.objects.filter(competition=competition_name, gameseason=gameseason, gameWeek=week)
    
    game_days = game_list.values_list('startTimestamp', flat=True).distinct()
    competition = competition_name
    
    picks = GamePicks.objects.filter(gameseason=gameseason, gameWeek=week, competition=competition_name)
    

    points = GamePicks.objects.filter(
        gameseason=gameseason,
        gameWeek=week,
        competition=competition_name,
        pick_correct=True,
    )
    points_total = points.count()
    picks_total = picks.count()
    # user_points = points.values('uid').order_by('-uid').annotate(wins=Count('uid')).order_by('-wins')
    user_points = points.values('uid').annotate(wins=Coalesce(Count('uid'), 0)).order_by('-wins', '-uid')
    users_w_points = user_points.values_list('uid', flat=True).distinct()
    players = GamePicks.objects.filter(gameseason=gameseason, gameWeek=week, competition=competition_name)
    players_names = players.values_list('uid', flat=True).distinct()
    players_ids = User.objects.filter(is_active=True, is_superuser=False).values_list('id', flat=True).distinct()
    wins_losses = Teams.objects.filter(gameseason=gameseason)

    winner_object = "week_{}_winner".format(week)
    week_winner = userSeasonPoints.objects.filter(**{winner_object: True},gameseason=gameseason).distinct() 

    user_weekly_stats = {}
    if request.user.is_authenticated:
        total_games_in_week = game_list.count()
        user_picks = current_user_picks(picks, request.user)

        # Base accuracy on picks made for games that are finished
        finished_games_slugs = game_list.filter(statusType='finished').values_list('slug', flat=True)
        user_picks_for_finished_games = user_picks.filter(slug__in=finished_games_slugs)
        total_graded_picks = user_picks_for_finished_games.count()
        correct_graded_picks = user_picks_for_finished_games.filter(pick_correct=True).count()

        accuracy = 0
        if total_graded_picks > 0:
            accuracy = round((correct_graded_picks / total_graded_picks) * 100, 1)

        # Get weekly points
        points_field = f"week_{week}_points"
        weekly_points = 0
        try:
            user_points_obj = userSeasonPoints.objects.get(userID=str(request.user.id), gameseason=gameseason)
            weekly_points = getattr(user_points_obj, points_field, 0)
        except userSeasonPoints.DoesNotExist:
            weekly_points = 0 # User may not have an entry yet
        
        user_weekly_stats = {
            'total_games_in_week': total_games_in_week,
            'correct_picks': correct_graded_picks, # show correct picks out of finished games
            'total_graded_picks': total_graded_picks,
            'accuracy': accuracy,
            'weekly_points': weekly_points if weekly_points is not None else 0,
        }

    template = loader.get_template('pickem/scores.html')

    context = {
        'game_list': game_list,
        'game_days': game_days,
        'competition': competition_name,
        'wins_losses': wins_losses,
        'picks': picks,
        'week': week,
        'user_points': user_points,
        'users_w_points': users_w_points,
        'players_names': players_names,
        'players_ids': players_ids,
        'week_winner': week_winner,
        'points_total': points_total,
        'show_week_stats_sidebar': picks_total > 0 or bool(players_ids),
        'game_weeks': range(1,19),
        'gameseason': gameseason,
        'user_weekly_stats': user_weekly_stats
    }
    return HttpResponse(template.render(context, request))

def submit_game_picks(request):
    if request.user.is_authenticated:
        return redirect_to_default_pool_route(request, 'family_pool_game_picks')

    return render_pick_page(request)


@family_member_required
def tenant_submit_game_picks(request, family_slug, pool_slug):
    return render_pick_page(request, tenant_context=request.tenant_context)


def render_pick_page(request, *, tenant_context=None):
    is_default_week = False
    if tenant_context and not has_real_family_membership(tenant_context.membership):
        raise Http404
    gameseason = tenant_context.pool.season if tenant_context else get_season()
    game_week, game_competition = get_current_week_context(gameseason)
    if not GameWeeks.objects.filter(
        date=date.today(),
        weekNumber=game_week,
        competition=game_competition,
    ).exists():
        is_default_week = True
    if tenant_context:
        game_competition = tenant_context.pool.competition

    game_list = GamesAndScores.objects.filter(
        gameseason=gameseason,
        gameWeek=str(game_week),
        competition=game_competition,
    ).distinct()
    game_days = game_list.values_list('startTimestamp', flat=True).distinct()
    competition = game_list.values_list('competition', flat=True).distinct()

    # Handle unauthenticated users gracefully
    if tenant_context:
        picks = GamePicks.objects.filter(
            pool=tenant_context.pool,
            gameseason=gameseason,
            gameWeek=str(game_week),
            competition=game_competition,
        )
        picks = current_user_picks(picks, request.user)
        pick_slugs = picks.values_list('slug', flat=True).distinct()
        pick_ids = picks.values_list('id', flat=True).distinct()
    else:
        # No picks context for logged-out users
        picks = GamePicks.objects.none()
        pick_slugs = []
        pick_ids = []

    wins_losses = list(Teams.objects.filter(gameseason=gameseason))
    # Resolved once here, not per game in the template: the lock filters
    # re-queried the whole week for every game (PYTHON-DJANGO-P).
    from pickem.utils import is_pick_locked_for_pool

    game_list = list(game_list)
    lock_pool = tenant_context.pool if tenant_context else None
    game_locked = {}
    game_lock_reasons = {}
    for game in game_list:
        is_locked, lock_reason = is_pick_locked_for_pool(game, lock_pool, week_games=game_list)
        game_locked[game.id] = is_locked
        game_lock_reasons[game.id] = lock_reason if is_locked else 'Available'
    multi_family_pick_targets = []
    pool_lock_map = {}
    if tenant_context and request.user.is_authenticated:
        multi_family_pick_targets = get_multi_family_pick_target_choices(
            user=request.user,
            current_pool=tenant_context.pool,
            season=gameseason,
            competition=game_competition,
        )
        if len(multi_family_pick_targets) > 1:
            pool_lock_map = build_pool_lock_map(game_list, multi_family_pick_targets)

    context = {
        'game_list': game_list,
        'game_days': game_days,
        'competition': game_competition,
        'wins_losses': wins_losses,
        'game_locked': game_locked,
        'game_lock_reasons': game_lock_reasons,
        'gameseason': gameseason,
        'week': game_week,
        'picks': picks,
        'pick_slugs': pick_slugs,
        'pick_ids': pick_ids,
        'is_default_week': is_default_week,
        'auth_required': not request.user.is_authenticated,
        'family': tenant_context.family if tenant_context else None,
        'pool': tenant_context.pool if tenant_context else None,
        'is_tenant_pick_page': tenant_context is not None,
        'multi_family_pick_targets': multi_family_pick_targets,
        'can_submit_to_multiple_families': len(multi_family_pick_targets) > 1,
        'pool_lock_map_json': json.dumps(pool_lock_map),
        'pool_allow_tiebreaker': (
            pool_allows_tiebreaker(tenant_context.pool) if tenant_context else True
        ),
    }

    if request.method == 'POST':
        if not tenant_context:
            return JsonResponse({'error': True, 'message': 'Authentication required'}, status=403)

        form = PickSubmissionForm(request.POST)
        if not form.is_valid():
            return JsonResponse({'error': True, 'message': 'Invalid pick'}, status=400)

        game = GamesAndScores.objects.filter(
            id=form.cleaned_data['game_id'],
            gameseason=tenant_context.pool.season,
            gameWeek=str(game_week),
            competition=tenant_context.pool.competition,
        ).first()
        if not game:
            return JsonResponse({'error': True, 'message': 'Invalid pick'}, status=400)

        selected_pick = form.cleaned_data['pick']
        if selected_pick not in [game.awayTeamSlug, game.homeTeamSlug]:
            return JsonResponse({'error': True, 'message': 'Invalid pick'}, status=400)

        from pickem.utils import is_pick_locked_for_pool

        is_locked, lock_reason = is_pick_locked_for_pool(game, tenant_context.pool)
        if is_locked:
            return JsonResponse({
                'error': True,
                'message': f'Cannot submit pick: {lock_reason}',
            }, status=400)

        tiebreaker_score = form.cleaned_data.get('tieBreakerScore')
        tiebreaker_yards = form.cleaned_data.get('tieBreakerYards')
        collect_tiebreaker = game.tieBreakerGame and pool_allows_tiebreaker(tenant_context.pool)
        if collect_tiebreaker and (tiebreaker_score is None or tiebreaker_yards is None):
            return JsonResponse({
                'error': True,
                'message': 'Tiebreaker fields are required for this game',
            }, status=400)

        apply_to_all_families = request.POST.get('apply_to_all_families') == '1'
        selected_pool_ids = request.POST.getlist('target_pool_ids')
        target_pools = get_multi_family_pick_target_pools(
            user=request.user,
            current_pool=tenant_context.pool,
            game=game,
            apply_to_all_families=apply_to_all_families,
            selected_pool_ids=selected_pool_ids,
            always_include_current_when_selected=False,
        )
        writable_pools, locked_pools = partition_target_pools_by_lock(game, target_pools)
        saved_picks = []
        saved_pools = []
        for target_pool in writable_pools:
            saved_picks.append(save_server_derived_pick(
                user=request.user,
                pool=target_pool,
                game=game,
                selected_pick=selected_pick,
                tiebreaker_score=tiebreaker_score if game.tieBreakerGame else None,
                tiebreaker_yards=tiebreaker_yards if game.tieBreakerGame else None,
            ))
            saved_pools.append({
                'pool_id': target_pool.id,
                'family': target_pool.family.name,
                'pool': target_pool.name,
            })
        skipped_pools = [
            {
                'pool_id': pool.id,
                'family': pool.family.name,
                'pool': pool.name,
                'reason': reason,
            }
            for pool, reason in locked_pools
        ]

        if not saved_picks:
            return JsonResponse({
                'error': True,
                'message': 'Cannot submit pick: all selected family pools are locked',
                'skipped_pools': skipped_pools,
            }, status=400)

        current_pick = next(
            (saved_pick for saved_pick in saved_picks if saved_pick.pool_id == tenant_context.pool.id),
            saved_picks[0],
        )
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'pick_id': current_pick.id,
                'saved_count': len(saved_picks),
                'saved_pool_ids': [saved_pick.pool_id for saved_pick in saved_picks],
                'saved_pools': saved_pools,
                'skipped_count': len(skipped_pools),
                'skipped_pools': skipped_pools,
            })
        return redirect(
            'family_pool_game_picks',
            family_slug=tenant_context.family.slug,
            pool_slug=tenant_context.pool.slug,
        )

    return render(request, 'pickem/picks.html', context)


@login_required
def edit_game_pick(request):
    if request.user.is_authenticated:
        return redirect_to_default_pool_route(request, 'family_pool_game_picks')


@family_member_required
def tenant_edit_game_pick(request, family_slug, pool_slug):
    """Handle editing of existing game picks"""
    from pickem.utils import is_pick_locked_for_pool
    from django.http import JsonResponse
    
    if request.method != 'POST':
        return JsonResponse({'error': True, 'message': 'Only POST requests allowed'}, status=405)
    
    tenant_context = getattr(request, 'tenant_context', None)
    if tenant_context is None or not has_real_family_membership(tenant_context.membership):
        raise Http404

    try:
        pick_id = request.POST.get('pick_id')
        new_pick = request.POST.get('pick')
        tiebreaker_score = request.POST.get('tieBreakerScore', '')
        tiebreaker_yards = request.POST.get('tieBreakerYards', '')
        
        if not pick_id or not new_pick:
            return JsonResponse({'error': True, 'message': 'Missing required fields'}, status=400)
        
        # Get the existing pick through current pool and user scope before any lock/team checks.
        try:
            existing_pick = GamePicks.objects.get(
                id=pick_id,
                pool=tenant_context.pool,
                userID=str(request.user.id),
            )
        except GamePicks.DoesNotExist:
            return JsonResponse({'error': True, 'message': 'Pick not found or unauthorized'}, status=404)
        
        # Get the game to check if it's locked
        try:
            game = GamesAndScores.objects.get(
                id=existing_pick.pick_game_id,
                gameseason=tenant_context.pool.season,
                competition=tenant_context.pool.competition,
            )
        except GamesAndScores.DoesNotExist:
            return JsonResponse({'error': True, 'message': 'Game not found'}, status=404)
        
        # Check if the game is locked
        is_locked, lock_reason = is_pick_locked_for_pool(game, tenant_context.pool)
        if is_locked:
            return JsonResponse({
                'error': True, 
                'message': f'Cannot edit pick: {lock_reason}'
            }, status=400)
        
        # Validate the new pick is for the correct game
        if new_pick not in [game.awayTeamSlug, game.homeTeamSlug]:
            return JsonResponse({'error': True, 'message': 'Invalid team selection'}, status=400)
        
        # Validate tiebreaker if this is a tiebreaker game and the pool uses them
        if game.tieBreakerGame and pool_allows_tiebreaker(tenant_context.pool):
            if not tiebreaker_score or not tiebreaker_yards:
                return JsonResponse({
                    'error': True, 
                    'message': 'Tiebreaker fields are required for this game'
                }, status=400)
            
            try:
                score_val = int(tiebreaker_score)
                yards_val = int(tiebreaker_yards)
                if score_val < 0 or score_val > 200 or yards_val < 0 or yards_val > 2000:
                    return JsonResponse({
                        'error': True, 
                        'message': 'Tiebreaker values out of valid range'
                    }, status=400)
            except ValueError:
                return JsonResponse({
                    'error': True, 
                    'message': 'Tiebreaker values must be numbers'
                }, status=400)
        
        apply_to_all_families = request.POST.get('apply_to_all_families') == '1'
        selected_pool_ids = request.POST.getlist('target_pool_ids')
        if apply_to_all_families and not selected_pool_ids:
            return JsonResponse({
                'error': True,
                'message': 'Choose at least one family to edit',
            }, status=400)
        target_pools = get_multi_family_pick_target_pools(
            user=request.user,
            current_pool=tenant_context.pool,
            game=game,
            apply_to_all_families=apply_to_all_families,
            selected_pool_ids=selected_pool_ids,
            always_include_current_when_selected=False,
        )

        writable_pools, locked_pools = partition_target_pools_by_lock(game, target_pools)
        saved_picks = []
        saved_pools = []
        for target_pool in writable_pools:
            saved_picks.append(save_server_derived_pick(
                user=request.user,
                pool=target_pool,
                game=game,
                selected_pick=new_pick,
                tiebreaker_score=int(tiebreaker_score) if game.tieBreakerGame and tiebreaker_score else None,
                tiebreaker_yards=int(tiebreaker_yards) if game.tieBreakerGame and tiebreaker_yards else None,
            ))
            saved_pools.append({
                'pool_id': target_pool.id,
                'family': target_pool.family.name,
                'pool': target_pool.name,
            })
        skipped_pools = [
            {
                'pool_id': pool.id,
                'family': pool.family.name,
                'pool': pool.name,
                'reason': reason,
            }
            for pool, reason in locked_pools
        ]

        if not saved_picks:
            return JsonResponse({
                'error': True,
                'message': 'Cannot edit pick: all selected family pools are locked',
                'skipped_pools': skipped_pools,
            }, status=400)

        # Return success response
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'message': 'Pick updated successfully',
                'saved_count': len(saved_picks),
                'saved_pool_ids': [saved_pick.pool_id for saved_pick in saved_picks],
                'saved_pools': saved_pools,
                'skipped_count': len(skipped_pools),
                'skipped_pools': skipped_pools,
            })
        else:
            # For non-AJAX requests, redirect back to picks page
            return redirect(
                'family_pool_game_picks',
                family_slug=tenant_context.family.slug,
                pool_slug=tenant_context.pool.slug,
            )
            
    except Exception:
        logger.exception('Error updating pick')
        error_msg = 'Error updating pick. Please try again.'
        return JsonResponse({'error': True, 'message': error_msg}, status=500)


def rules(request):
    if request.user.is_authenticated:
        return redirect_to_default_pool_route(request, 'family_pool_rules')
    return render_rules_page(request)


@login_required
def profile(request):
    gameseason = get_season()
    
    # Get or create user profile
    user_profile, created = UserProfile.objects.get_or_create(user=request.user)
    
    # Get all unique NFL teams for the favorite team dropdown
    teams = Teams.objects.values('teamNameSlug', 'teamNameName', 'teamLogo').distinct().order_by('teamNameName')
    
    if request.method == 'POST':
        # Handle AJAX requests for settings updates
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            try:
                data = json.loads(request.body)
                setting_name = data.get('setting')
                setting_value = _coerce_json_bool(data.get('value'))
                
                # Update the specific setting
                if setting_name == 'email_notifications':
                    user_profile.email_notifications = setting_value
                elif setting_name == 'dark_mode':
                    user_profile.dark_mode = setting_value
                elif setting_name == 'private_profile':
                    user_profile.private_profile = setting_value
                else:
                    return JsonResponse({'success': False, 'error': 'invalid_setting'}, status=400)
                
                user_profile.save()
                return JsonResponse({'success': True})
            except json.JSONDecodeError:
                return JsonResponse({'success': False, 'error': 'invalid_json'}, status=400)
            except ValueError:
                return JsonResponse({'success': False, 'error': 'invalid_setting_value'}, status=400)
            except Exception:
                return JsonResponse({'success': False, 'error': 'unable_to_update_profile'}, status=400)
        
        # Handle form submissions for profile updates
        else:
            import re
            from django.contrib import messages
            
            username = request.POST.get('username', '').strip()
            tagline = request.POST.get('tagline', '').strip()
            favorite_team = request.POST.get('favorite_team', '').strip()
            phone_number = request.POST.get('phone_number', '').strip()
            
            # Validation
            errors = []
            
            # Username validation
            if username:
                if len(username) < 3:
                    errors.append('Username must be at least 3 characters long.')
                elif len(username) > 30:
                    errors.append('Username must be less than 30 characters.')
                elif not re.match(r'^[a-zA-Z0-9._-]+$', username):
                    errors.append('Username can only contain letters, numbers, periods, underscores, and hyphens.')
                elif User.objects.filter(username__iexact=username).exclude(id=request.user.id).exists():
                    errors.append('This username is already taken.')
            
            # Tagline validation
            if tagline and len(tagline) > 200:
                errors.append('Tagline must be less than 200 characters.')
            
            # Phone number validation (basic)
            if phone_number:
                cleaned_phone = re.sub(r'[^\d]', '', phone_number)
                if len(cleaned_phone) < 10:
                    errors.append('Please enter a valid phone number.')
            
            if errors:
                for error in errors:
                    messages.error(request, error)
            else:
                # Update user fields
                if username:
                    request.user.username = username
                
                # Update profile fields
                user_profile.tagline = tagline
                user_profile.favorite_team = favorite_team if favorite_team else None
                user_profile.phone_number = phone_number if phone_number else None
                try:
                    with transaction.atomic():
                        if username:
                            request.user.save()
                        user_profile.save()
                except IntegrityError:
                    messages.error(request, 'This username is already taken.')
                else:
                    messages.success(request, 'Profile updated successfully!')
                    return redirect('profile')
    
    context = {
        'user_profile': user_profile,
        'teams': teams,
        'gameseason': gameseason,
    }
    
    return render(request, 'pickem/profile.html', context)




def user_profile(request, user_id):
    """Global profile route used when no family/pool tenant is selected."""
    if request.user.is_authenticated:
        return render_user_profile(request, user_id, tenant_context=None)
    raise Http404


@family_member_required
def tenant_user_profile(request, family_slug, pool_slug, user_id):
    return render_user_profile(request, user_id, tenant_context=request.tenant_context)


def pool_scoped_pick_stats(*, user_id, pool, season):
    """One player's pick accuracy within a single pool.

    Reads GamePicks directly rather than userStats: per-pool userStats rows are
    only written by an explicit ``update_stats --pool`` run, so on a normally
    scheduled deployment they are absent and the profile showed 0% next to a
    non-zero points total.

    "Lifetime" here means lifetime *in this pool*, which is what a pool-scoped
    page should say. Auto-picks are excluded from accuracy, matching
    update_stats.
    """
    graded = GamePicks.objects.filter(
        pool=pool, userID=str(user_id), auto_pick=False, pick_correct__isnull=False,
    ).filter(pick_game_id__in=GamesAndScores.objects.filter(
        gameScored=True
    ).values('id'))

    def _tally(qs):
        total = qs.values('pick_game_id').distinct().count()
        correct = qs.filter(pick_correct=True).values('pick_game_id').distinct().count()
        return correct, total, (round(correct / total * 100) if total else 0)

    season_correct, season_total, season_pct = _tally(graded.filter(gameseason=season))
    life_correct, life_total, life_pct = _tally(graded)

    return {
        'pick_accuracy_current': season_pct,
        'pick_accuracy_lifetime': life_pct,
        'correct_picks': life_correct,
        'total_picks_made': life_total,
        'correct_picks_season': season_correct,
        'total_picks_season': season_total,
    }


def render_user_profile(request, user_id, *, tenant_context=None):
    if tenant_context is None and not request.user.is_authenticated:
        raise Http404
    if tenant_context:
        if getattr(request.user, 'is_superuser', False):
            # God mode: superusers can open any active user's profile while
            # observing a family, including their own when they hold no real
            # membership there (e.g. via the navbar "My Profile" link). Real
            # members still require an actual active membership below, which
            # keeps cross-tenant profile URLs blocked for everyone else.
            profile_user = get_object_or_404(User, id=user_id, is_active=True)
        else:
            profile_user = get_object_or_404(
                User,
                id=user_id,
                is_active=True,
                family_memberships__family=tenant_context.family,
                family_memberships__status=FamilyMembership.Status.ACTIVE,
            )
        gameseason = tenant_context.pool.season
        points_scope = userSeasonPoints.objects.filter(pool=tenant_context.pool)
        picks_scope = GamePicks.objects.filter(pool=tenant_context.pool)
        stats_scope = userStats.objects.filter(pool=tenant_context.pool)
        posts_scope = MessageBoardPost.objects.filter(family=tenant_context.family)
    else:
        profile_user = get_object_or_404(User, id=user_id)
        gameseason = get_season()
        points_scope = userSeasonPoints.objects.all()
        picks_scope = GamePicks.objects.all()
        # Non-tenant (global) profile view: the all-time stats live in the
        # pool-null row; per-pool rows would make .first() nondeterministic.
        stats_scope = userStats.objects.filter(pool__isnull=True)
        posts_scope = MessageBoardPost.objects.all()

    gameseason_display = get_season(display_name=True)
    user_profile, _created = UserProfile.objects.get_or_create(user=profile_user)

    if user_profile.private_profile and request.user != profile_user:
        teams = Teams.objects.values(
            'teamNameSlug',
            'teamNameName',
            'teamLogo',
        ).distinct().order_by('teamNameName')
        return render(request, 'pickem/user_profile_private.html', {
            'profile_user': profile_user,
            'user_profile': user_profile,
            'teams': teams,
            'family': tenant_context.family if tenant_context else None,
            'pool': tenant_context.pool if tenant_context else None,
            'gameseason': gameseason,
        })

    season_points = points_scope.filter(
        userID=str(user_id),
        gameseason=gameseason,
    ).first()
    all_season_points = points_scope.filter(userID=str(user_id))
    user_stats_obj = stats_scope.filter(userID=str(user_id)).first()

    stats = {
        'seasons_won': all_season_points.filter(year_winner=True).count(),
        'weeks_won_current_season': 0,
        'weeks_won_total': 0,
        'current_season_points': 0,
        'best_season_points': 0,
        'best_rank': None,
        'total_lifetime_points': 0,
        'pick_accuracy_current': 0,
        'pick_accuracy_lifetime': 0,
        'total_picks_made': 0,
        'correct_picks': 0,
        'favorite_team': None,
        'favorite_team_logo': None,
        'years_playing': 0,
        'current_season_rank': 'N/A',
        'perfect_weeks': 0,
    }

    if season_points:
        stats['current_season_points'] = season_points.total_points or 0
        stats['weeks_won_current_season'] = sum(
            1
            for week in range(1, 19)
            if getattr(season_points, f'week_{week}_winner', False)
        )

    if all_season_points.exists():
        stats['total_lifetime_points'] = all_season_points.aggregate(
            total=Coalesce(Sum('total_points'), 0)
        )['total']
        # Coalesce nulls to 0: Postgres sorts NULL total_points FIRST under
        # DESC (SQLite sorts it last), so an unscored current-season row
        # would otherwise outrank a real prior-season total in production.
        best_season = all_season_points.annotate(
            _total_points=Coalesce('total_points', 0)
        ).order_by('-_total_points').first()
        if best_season:
            best_points = best_season.total_points or 0
            stats['best_season_points'] = best_points
            # Rank via COUNT instead of fetching every standings row into
            # Python: count rows that sort ahead under the same
            # ('-total_points', 'userID') ordering (nulls treated as 0),
            # then +1.
            # Competition ranking: everyone on the same total shares a rank,
            # matching current_season_rank and every other rank on the site.
            # The old tiebreak compared userID as a STRING, so '10' sorted
            # before '7' and eight tied players counted as ahead -- the profile
            # showed rank 1 and rank 9 for the same user in the same season.
            better_count = points_scope.filter(
                gameseason=best_season.gameseason,
            ).annotate(
                _points=Coalesce('total_points', 0)
            ).filter(_points__gt=best_points).count()
            stats['best_rank'] = better_count + 1
        stats['weeks_won_total'] = sum(
            1
            for season in all_season_points
            for week in range(1, 19)
            if getattr(season, f'week_{week}_winner', False)
        )
        stats['years_playing'] = all_season_points.values('gameseason').distinct().count()

    if tenant_context:
        # Compute this one user's pick stats directly from their picks in THIS
        # pool. update_stats only writes per-pool userStats rows when given an
        # explicit --pool, which the scheduler never does, so the pool-scoped
        # row usually does not exist and the page rendered zeros next to a
        # non-zero points total. One user, a couple of queries, never stale.
        stats.update(
            pool_scoped_pick_stats(
                user_id=user_id, pool=tenant_context.pool, season=gameseason,
            )
        )
    elif user_stats_obj:
        stats['perfect_weeks'] = user_stats_obj.perfectWeeksSeason or 0
        stats['pick_accuracy_current'] = user_stats_obj.pickPercentSeason or 0
        stats['pick_accuracy_lifetime'] = user_stats_obj.pickPercentTotal or 0
        stats['total_picks_made'] = user_stats_obj.totalPicksTotal or 0
        stats['correct_picks'] = user_stats_obj.correctPickTotalTotal or 0

    # Only reveal picks for games that have kicked off: showing not-yet-started
    # picks (e.g. a lone opening-night pick) leaks them to other players.
    started_game_slugs = GamesAndScores.objects.filter(
        gameseason=gameseason,
        startTimestamp__lte=timezone.now(),
    ).values('slug')
    user_picks = picks_scope.filter(
        userID=str(user_id),
        gameseason=gameseason,
        slug__in=started_game_slugs,
    )
    team_pick_stats = user_picks.values('pick').annotate(
        count=Count('pick')
    ).order_by('-count')
    total_picks = user_picks.count()
    # -id: the dict comprehension keeps whichever row iterates LAST for a
    # given slug, so descending order makes the lowest-id row win — matching
    # the old per-slug `.first()` lookup this replaced (unordered .first()
    # implicitly orders by pk ascending). Defensive: every current Teams
    # write path upserts by id, so a slug collision shouldn't occur today.
    teams_by_slug = {
        team.teamNameSlug: team
        for team in Teams.objects.filter(
            teamNameSlug__in=[row['pick'] for row in team_pick_stats]
        ).order_by('-id')
    }
    modern_colors = [
        'rgba(99, 102, 241, 0.8)',
        'rgba(168, 85, 247, 0.8)',
        'rgba(236, 72, 153, 0.8)',
        'rgba(245, 158, 11, 0.8)',
        'rgba(34, 197, 94, 0.8)',
        'rgba(6, 182, 212, 0.8)',
    ]
    team_chart_data = []
    team_chart_labels = []
    team_chart_colors = []
    team_chart_slugs = []
    team_chart_logos = []
    team_abbreviations = {
        'arizona-cardinals': 'ARI',
        'atlanta-falcons': 'ATL',
        'atl': 'ATL',
        'ari': 'ARI',
    }
    for i, team_stat in enumerate(team_pick_stats):
        team_slug = team_stat['pick']
        pick_count = team_stat['count']
        percentage = round((pick_count / total_picks) * 100, 1) if total_picks else 0
        team = teams_by_slug.get(team_slug)
        display_name = team_abbreviations.get(team_slug, team_slug.replace('-', ' ').title())
        team_chart_data.append(percentage)
        team_chart_labels.append(display_name)
        team_chart_slugs.append(team_slug)
        team_chart_logos.append(team.teamLogo if team and team.teamLogo else '/static/images/nfl.svg')
        team_chart_colors.append(modern_colors[i % len(modern_colors)])

    most_picked_teams = []
    if team_chart_data:
        max_percentage = team_chart_data[0]
        for i, percentage in enumerate(team_chart_data):
            if percentage != max_percentage:
                break
            most_picked_teams.append({
                'slug': team_chart_slugs[i],
                'label': team_chart_labels[i],
                'percentage': percentage,
            })

    if user_profile.favorite_team:
        favorite_team = Teams.objects.filter(teamNameSlug=user_profile.favorite_team).first()
        if favorite_team:
            stats['favorite_team'] = favorite_team.teamNameName
            stats['favorite_team_logo'] = favorite_team.teamLogo

    # A rank means nothing until at least one game of the season is scored
    # (before that, everyone ties at zero and the "rank" is just row order).
    season_has_scored_games = GamesAndScores.objects.filter(
        gameseason=gameseason,
        gameScored=True,
    ).exists()
    if season_points and season_has_scored_games:
        stats['current_season_rank'] = points_scope.filter(
            gameseason=gameseason,
            total_points__gt=season_points.total_points,
        ).count() + 1

    recent_picks = user_picks.select_related().order_by('-gameWeek')[:5]
    posts_count = posts_scope.filter(user_id=user_id, is_active=True).count()

    context = {
        'profile_user': profile_user,
        'user_profile': user_profile,
        'user_stats_obj': user_stats_obj,
        'stats': stats,
        'recent_picks': recent_picks,
        'posts_count': posts_count,
        'gameseason': gameseason,
        'gameseason_display': gameseason_display,
        'is_own_profile': request.user == profile_user,
        # Raw lists; the template serialises them with |json_script (safe
        # against </script> breakouts, unlike json.dumps + |safe).
        'team_chart_data': team_chart_data,
        'team_chart_labels': team_chart_labels,
        'team_chart_colors': team_chart_colors,
        'team_chart_slugs': team_chart_slugs,
        'team_chart_logos': team_chart_logos,
        'most_picked_teams': most_picked_teams,
        'family': tenant_context.family if tenant_context else None,
        'pool': tenant_context.pool if tenant_context else None,
        'membership': tenant_context.membership if tenant_context else None,
    }

    return render(request, 'pickem/user_profile.html', context)


@login_required
@require_http_methods(["POST"])
def check_username(request):
    """
    Check if a username is available.
    Returns JSON with availability status and message.
    """
    try:
        data = json.loads(request.body)
        username = data.get('username', '').strip()
        
        if not username:
            return JsonResponse({
                'success': False,
                'message': 'Username is required'
            })

        return JsonResponse({
            'success': True,
            'message': 'Username can be checked on save.'
        })
        
    except Exception:
        return JsonResponse({
            'success': False,
            'error': 'invalid_request'
        }, status=400)


@login_required
@require_http_methods(["POST"])
def toggle_theme(request):
    """
    Dedicated endpoint for handling theme toggle requests.
    Accepts JSON with theme preference and updates user profile.
    """
    try:
        data = json.loads(request.body)
        theme = data.get('theme', 'light')
        
        # Get or create user profile
        user_profile, created = UserProfile.objects.get_or_create(user=request.user)
        
        # Update dark mode setting based on theme
        user_profile.dark_mode = (theme == 'dark')
        user_profile.save()
        
        return JsonResponse({
            'success': True,
            'theme': theme,
            'dark_mode': user_profile.dark_mode
        })
        
    except Exception:
        return JsonResponse({
            'success': False,
            'error': 'invalid_request'
        }, status=400)


# =============================================================================
# MESSAGE BOARD VIEWS
# =============================================================================

@family_member_required
def tenant_messages(request, family_slug, pool_slug):
    """Dedicated Reddit-style message board page for a family/pool."""
    from django.core.paginator import Paginator

    tenant_context = request.tenant_context
    family = tenant_context.family
    pool = tenant_context.pool

    posts_qs = (
        MessageBoardPost.objects.filter(family=family, is_active=True)
        .select_related('user')
        .prefetch_related('user__socialaccount_set')
        .order_by('-is_pinned', '-created_at')
    )
    paginator = Paginator(posts_qs, 15)
    posts = paginator.get_page(request.GET.get('page'))

    # The viewer's existing vote per visible post, so arrows render active.
    page_post_ids = [post.id for post in posts]
    user_votes = {
        vote.post_id: vote.vote_type
        for vote in MessageBoardVote.objects.filter(
            user=request.user, family=family, post_id__in=page_post_ids
        )
    }
    for post in posts:
        post.viewer_vote = user_votes.get(post.id, 0)

    context = {
        'family': family,
        'pool': pool,
        'membership': tenant_context.membership,
        'gameseason': pool.season or get_season(),
        'posts': posts,
        'total_posts': paginator.count,
        'is_moderator': is_board_moderator(request),
    }
    return render(request, 'pickem/family_messages.html', context)


@login_required
@require_http_methods(["POST"])
def create_post(request):
    return message_board_not_found()


@family_member_required
@require_http_methods(["POST"])
def tenant_create_post(request, family_slug, pool_slug):
    return create_post_for_family(request, request.tenant_context.family)


def message_board_not_found():
    return JsonResponse({'success': False, 'error': 'Not found'}, status=404)


def board_display_name(user):
    """Display name for JSON message-board payloads.

    Reuses the display_name template filter so the JS-rendered comment authors
    and the server-rendered post authors can never drift apart.
    """
    from pickem_homepage.templatetags.pickem_homepage_extras import display_name

    return display_name(user)


def board_avatar_url(user):
    """Return the user's social avatar URL, or '' when they have none.

    Returning an empty string (rather than a placeholder image) lets the
    client render the same initials badge the server-rendered post cards use
    for avatar-less users, keeping posts and comments visually consistent.
    """
    try:
        social_account = user.socialaccount_set.first()
        if social_account:
            return social_account.get_avatar_url()
    except Exception:
        pass
    return ''


def create_post_for_family(request, family):
    content = request.POST.get('content', '').strip()
    title = request.POST.get('title', '').strip()

    if not title and content:
        title = content[:50] + ('...' if len(content) > 50 else '')

    if not content:
        return JsonResponse({
            'success': False,
            'errors': {'content': ['This field is required.']}
        }, status=400)

    if len(content) > 2000:
        return JsonResponse({
            'success': False,
            'errors': {'content': ['Message too long. Please keep it under 2000 characters.']}
        }, status=400)

    # The form input has maxlength=200, but a crafted request bypasses it and
    # would overflow the CharField into a raw DB error.
    if len(title) > 200:
        return JsonResponse({
            'success': False,
            'errors': {'title': ['Title too long. Please keep it under 200 characters.']}
        }, status=400)

    try:
        post = MessageBoardPost.objects.create(
            family=family,
            user=request.user,
            title=title,
            content=content
        )
        
        return JsonResponse({
            'success': True,
            'post_id': post.id,
            'message': 'Message sent successfully!'
        })
    except Exception:
        return JsonResponse({
            'success': False,
            'errors': {'general': ['Something went wrong. Please try again.']}
        }, status=500)


@login_required
@require_http_methods(["POST"])
def create_comment(request):
    return message_board_not_found()


@family_member_required
@require_http_methods(["POST"])
def tenant_create_comment(request, family_slug, pool_slug):
    return create_comment_for_family(request, request.tenant_context.family)


# Maximum reply nesting. Depth is computed by walking the parent chain (one
# query per level), so an uncapped chain is both a rendering and a query-storm
# problem; deeper replies are rejected at create time.
MAX_COMMENT_DEPTH = 8


def create_comment_for_family(request, family):
    try:
        data = json.loads(request.body)
        post_id = data.get('post_id')
        parent_id = data.get('parent_id')
        content = data.get('content', '').strip()

        if not content:
            return JsonResponse({
                'success': False,
                'error': 'Comment content is required'
            }, status=400)

        post = get_object_or_404(
            MessageBoardPost,
            id=post_id,
            family=family,
            is_active=True,
        )

        parent = None
        if parent_id:
            parent = get_object_or_404(
                MessageBoardComment,
                id=parent_id,
                family=family,
                post=post,
                is_active=True,
            )
            if parent.depth + 1 > MAX_COMMENT_DEPTH:
                return JsonResponse({
                    'success': False,
                    'error': 'Reply nesting is too deep'
                }, status=400)

        comment = MessageBoardComment.objects.create(
            family=family,
            post=post,
            user=request.user,
            parent=parent,
            content=content
        )

        return JsonResponse({
            'success': True,
            'comment': {
                'id': comment.id,
                'content': comment.content,
                'user': request.user.username,
                'user_display': board_display_name(request.user),
                'avatar': board_avatar_url(request.user),
                'created_at': comment.created_at.strftime('%Y-%m-%d %H:%M'),
                'score': comment.score,
                'depth': comment.depth,
                'parent_id': parent_id,
                'user_id': request.user.id,
            }
        })

    except Http404:
        return message_board_not_found()
    except json.JSONDecodeError:
        return JsonResponse({
            'success': False,
            'error': 'Invalid JSON data'
        }, status=400)
    except Exception:
        logger.exception('Message board request failed')
        return JsonResponse({
            'success': False,
            'error': 'Something went wrong. Please try again.'
        }, status=500)


@login_required
@require_http_methods(["POST"])
def vote_post(request):
    return message_board_not_found()


@family_member_required
@require_http_methods(["POST"])
def tenant_vote_post(request, family_slug, pool_slug):
    return vote_post_for_family(request, request.tenant_context.family)


def vote_post_for_family(request, family):
    try:
        data = json.loads(request.body)
        post_id = data.get('post_id')
        vote_type = data.get('vote_type')

        if vote_type not in [1, -1]:
            return JsonResponse({
                'success': False,
                'error': 'Invalid vote type'
            }, status=400)

        post = get_object_or_404(
            MessageBoardPost,
            id=post_id,
            family=family,
            is_active=True,
        )

        existing_vote = MessageBoardVote.objects.filter(
            family=family,
            user=request.user,
            post=post,
        ).first()

        if existing_vote:
            if existing_vote.vote_type == vote_type:
                existing_vote.delete()
                action = 'removed'
            else:
                existing_vote.vote_type = vote_type
                existing_vote.save()
                action = 'changed'
        else:
            # get_or_create: two simultaneous first-votes would both miss the
            # lookup above; the insert-race loser must land on the existing
            # row instead of an IntegrityError 500.
            vote, vote_created = MessageBoardVote.objects.get_or_create(
                user=request.user,
                post=post,
                defaults={'family': family, 'vote_type': vote_type},
            )
            if vote_created or vote.vote_type == vote_type:
                action = 'added'
            else:
                vote.vote_type = vote_type
                vote.save()
                action = 'changed'

        post.refresh_from_db()

        return JsonResponse({
            'success': True,
            'action': action,
            'score': post.score,
            'upvotes': post.upvotes,
            'downvotes': post.downvotes
        })

    except Http404:
        return message_board_not_found()
    except json.JSONDecodeError:
        return JsonResponse({
            'success': False,
            'error': 'Invalid JSON data'
        }, status=400)
    except Exception:
        logger.exception('Message board request failed')
        return JsonResponse({
            'success': False,
            'error': 'Something went wrong. Please try again.'
        }, status=500)


@login_required
@require_http_methods(["POST"])
def vote_comment(request):
    return message_board_not_found()


@family_member_required
@require_http_methods(["POST"])
def tenant_vote_comment(request, family_slug, pool_slug):
    return vote_comment_for_family(request, request.tenant_context.family)


def vote_comment_for_family(request, family):
    try:
        data = json.loads(request.body)
        comment_id = data.get('comment_id')
        vote_type = data.get('vote_type')

        if vote_type not in [1, -1]:
            return JsonResponse({
                'success': False,
                'error': 'Invalid vote type'
            }, status=400)

        comment = get_object_or_404(
            MessageBoardComment,
            id=comment_id,
            family=family,
            is_active=True,
        )

        existing_vote = MessageBoardVote.objects.filter(
            family=family,
            user=request.user,
            comment=comment,
        ).first()

        if existing_vote:
            if existing_vote.vote_type == vote_type:
                existing_vote.delete()
                action = 'removed'
            else:
                existing_vote.vote_type = vote_type
                existing_vote.save()
                action = 'changed'
        else:
            # get_or_create: see vote_post_for_family — the insert-race loser
            # must land on the existing row, not an IntegrityError 500.
            vote, vote_created = MessageBoardVote.objects.get_or_create(
                user=request.user,
                comment=comment,
                defaults={'family': family, 'vote_type': vote_type},
            )
            if vote_created or vote.vote_type == vote_type:
                action = 'added'
            else:
                vote.vote_type = vote_type
                vote.save()
                action = 'changed'

        comment.refresh_from_db()

        return JsonResponse({
            'success': True,
            'action': action,
            'score': comment.score,
            'upvotes': comment.upvotes,
            'downvotes': comment.downvotes
        })

    except Http404:
        return message_board_not_found()
    except json.JSONDecodeError:
        return JsonResponse({
            'success': False,
            'error': 'Invalid JSON data'
        }, status=400)
    except Exception:
        logger.exception('Message board request failed')
        return JsonResponse({
            'success': False,
            'error': 'Something went wrong. Please try again.'
        }, status=500)


def get_post_comments(request, post_id):
    return message_board_not_found()


@family_member_required
def tenant_get_post_comments(request, family_slug, pool_slug, post_id):
    return get_post_comments_for_family(request, request.tenant_context.family, post_id)


def get_post_comments_for_family(request, family, post_id):
    try:
        post = get_object_or_404(
            MessageBoardPost,
            id=post_id,
            family=family,
            is_active=True,
        )
        comments = MessageBoardComment.objects.filter(
            post=post,
            family=family,
            parent=None,
            is_active=True,
        ).select_related('user').prefetch_related(
            'user__socialaccount_set'
        ).order_by('-created_at')

        def serialize_comment(comment):
            replies = MessageBoardComment.objects.filter(
                parent=comment,
                family=family,
                is_active=True,
            ).select_related('user').prefetch_related(
                'user__socialaccount_set'
            ).order_by('created_at')
            data = {
                'id': comment.id,
                'content': comment.content,
                'user': comment.user.username,
                'user_display': board_display_name(comment.user),
                'user_id': comment.user_id,
                'avatar': board_avatar_url(comment.user),
                'created_at': comment.created_at.strftime('%Y-%m-%d %H:%M'),
                'score': comment.score,
                'depth': comment.depth,
                'replies': [serialize_comment(reply) for reply in replies]
            }
            return data

        comments_data = [serialize_comment(comment) for comment in comments]

        return JsonResponse({
            'success': True,
            'comments': comments_data,
            'total_comments': MessageBoardComment.objects.filter(
                post=post,
                family=family,
                is_active=True,
            ).count()
        })

    except Http404:
        return message_board_not_found()
    except Exception:
        logger.exception('Message board request failed')
        return JsonResponse({
            'success': False,
            'error': 'Something went wrong. Please try again.'
        }, status=500)


def is_board_moderator(request):
    """Owners/admins can moderate (delete) other members' posts and comments.

    Reads the role off request.tenant_context.membership rather than querying
    FamilyMembership: superusers get a synthetic, never-saved owner membership
    from require_tenant_context, so a DB lookup would wrongly deny them.
    """
    tenant_context = getattr(request, 'tenant_context', None)
    if tenant_context is None:
        return False
    return tenant_context.membership.role in (
        FamilyMembership.Role.OWNER, FamilyMembership.Role.ADMIN,
    )


@login_required
@require_http_methods(["POST"])
def edit_post(request, post_id):
    return message_board_not_found()


@family_member_required
@require_http_methods(["POST"])
def tenant_edit_post(request, family_slug, pool_slug, post_id):
    return edit_post_for_family(request, request.tenant_context.family, post_id)


def edit_post_for_family(request, family, post_id):
    try:
        post = get_object_or_404(
            MessageBoardPost,
            id=post_id,
            family=family,
            is_active=True,
        )
        if post.user_id != request.user.id:
            return JsonResponse({
                'success': False,
                'error': 'You can only edit your own post'
            }, status=403)

        data = json.loads(request.body)
        content = data.get('content', '').strip()
        title = data.get('title', '').strip()

        if not content:
            return JsonResponse({
                'success': False,
                'error': 'Content is required'
            }, status=400)

        if len(content) > 2000:
            return JsonResponse({
                'success': False,
                'error': 'Message too long. Please keep it under 2000 characters.'
            }, status=400)

        # The form input has maxlength=200, but a crafted request bypasses it
        # and would overflow the CharField into a raw DB error.
        if len(title) > 200:
            return JsonResponse({
                'success': False,
                'error': 'Title too long. Please keep it under 200 characters.'
            }, status=400)

        if not title:
            title = content[:50] + ('...' if len(content) > 50 else '')

        post.title = title
        post.content = content
        post.save(update_fields=['title', 'content', 'updated_at'])

        return JsonResponse({
            'success': True,
            'post': {
                'id': post.id,
                'title': post.title if post.title != post.content else '',
                'content': post.content,
            }
        })

    except Http404:
        return message_board_not_found()
    except json.JSONDecodeError:
        return JsonResponse({
            'success': False,
            'error': 'Invalid JSON data'
        }, status=400)
    except Exception:
        return JsonResponse({
            'success': False,
            'error': 'Something went wrong. Please try again.'
        }, status=500)


@login_required
@require_http_methods(["POST"])
def delete_post(request, post_id):
    return message_board_not_found()


@family_member_required
@require_http_methods(["POST"])
def tenant_delete_post(request, family_slug, pool_slug, post_id):
    return delete_post_for_family(request, request.tenant_context.family, post_id)


def delete_post_for_family(request, family, post_id):
    try:
        post = get_object_or_404(
            MessageBoardPost,
            id=post_id,
            family=family,
            is_active=True,
        )
        if post.user_id != request.user.id and not is_board_moderator(request):
            return JsonResponse({
                'success': False,
                'error': 'You do not have permission to delete this post'
            }, status=403)

        post.is_active = False
        post.save(update_fields=['is_active'])

        return JsonResponse({'success': True})

    except Http404:
        return message_board_not_found()
    except Exception:
        return JsonResponse({
            'success': False,
            'error': 'Something went wrong. Please try again.'
        }, status=500)


@login_required
@require_http_methods(["POST"])
def edit_comment(request, comment_id):
    return message_board_not_found()


@family_member_required
@require_http_methods(["POST"])
def tenant_edit_comment(request, family_slug, pool_slug, comment_id):
    return edit_comment_for_family(request, request.tenant_context.family, comment_id)


def edit_comment_for_family(request, family, comment_id):
    try:
        comment = get_object_or_404(
            MessageBoardComment,
            id=comment_id,
            family=family,
            is_active=True,
        )
        if comment.user_id != request.user.id:
            return JsonResponse({
                'success': False,
                'error': 'You can only edit your own comment'
            }, status=403)

        data = json.loads(request.body)
        content = data.get('content', '').strip()

        if not content:
            return JsonResponse({
                'success': False,
                'error': 'Comment content is required'
            }, status=400)

        comment.content = content
        comment.save(update_fields=['content', 'updated_at'])

        return JsonResponse({
            'success': True,
            'comment': {
                'id': comment.id,
                'content': comment.content,
            }
        })

    except Http404:
        return message_board_not_found()
    except json.JSONDecodeError:
        return JsonResponse({
            'success': False,
            'error': 'Invalid JSON data'
        }, status=400)
    except Exception:
        return JsonResponse({
            'success': False,
            'error': 'Something went wrong. Please try again.'
        }, status=500)


@login_required
@require_http_methods(["POST"])
def delete_comment(request, comment_id):
    return message_board_not_found()


@family_member_required
@require_http_methods(["POST"])
def tenant_delete_comment(request, family_slug, pool_slug, comment_id):
    return delete_comment_for_family(request, request.tenant_context.family, comment_id)


def delete_comment_for_family(request, family, comment_id):
    try:
        comment = get_object_or_404(
            MessageBoardComment,
            id=comment_id,
            family=family,
            is_active=True,
        )
        if comment.user_id != request.user.id and not is_board_moderator(request):
            return JsonResponse({
                'success': False,
                'error': 'You do not have permission to delete this comment'
            }, status=403)

        # Deactivate the whole reply subtree, not just this comment: replies
        # under an inactive parent are unreachable in every fetch path, so
        # leaving them active would inflate comment_count forever. The post
        # filter keeps the walk inside this thread, and excluding already
        # collected ids guarantees termination even on a corrupt parent cycle.
        subtree_ids = [comment.id]
        frontier = [comment.id]
        while frontier:
            frontier = list(
                MessageBoardComment.objects.filter(
                    parent_id__in=frontier,
                    post=comment.post,
                    is_active=True,
                ).exclude(id__in=subtree_ids).values_list('id', flat=True)
            )
            subtree_ids.extend(frontier)
        MessageBoardComment.objects.filter(id__in=subtree_ids).update(is_active=False)

        return JsonResponse({'success': True, 'deactivated_count': len(subtree_ids)})

    except Http404:
        return message_board_not_found()
    except Exception:
        return JsonResponse({
            'success': False,
            'error': 'Something went wrong. Please try again.'
        }, status=500)


# Commissioner Views
def legacy_commissioner_json_denial(request):
    if not request.user.is_authenticated:
        return JsonResponse(
            {'success': False, 'error': 'authentication_required'},
            status=401,
        )
    return JsonResponse({'success': False, 'error': 'not_found'}, status=404)


@never_cache
def commissioners(request):
    raise Http404()


@require_http_methods(["POST"])
def set_week_winner(request):
    return legacy_commissioner_json_denial(request)


@require_http_methods(["POST"])
def manage_banner(request):
    raise Http404()


@require_http_methods(["POST"])
def deactivate_banner(request):
    raise Http404()


def get_week_candidates(gameseason, week, competition):
    """Get candidates for week winner selection with tiebreaker info"""
    from django.db.models import Count, Max
    
    # Get all picks for the week
    week_picks = GamePicks.objects.filter(
        gameseason=gameseason,
        gameWeek=week,
        competition=competition,
        pick_correct=True
    )
    
    # Get user points for the week
    user_points = week_picks.values('uid').annotate(
        wins=Count('uid')
    ).order_by('-wins')
    
    if not user_points:
        return []
    
    # Get the highest score
    max_wins = user_points.first()['wins']
    
    # Get all users tied for the highest score
    candidates = []
    for user_data in user_points:
        if user_data['wins'] == max_wins:  # Only include top scorers
            # Get tiebreaker info
            tiebreaker_pick = GamePicks.objects.filter(
                uid=user_data['uid'],
                gameWeek=week,
                gameseason=gameseason,
                competition=competition,
                tieBreakerScore__isnull=False
            ).first()
            
            candidate = {
                'uid': user_data['uid'],
                'wins': user_data['wins'],
                'tiebreaker_score': tiebreaker_pick.tieBreakerScore if tiebreaker_pick else None,
                'tiebreaker_yards': tiebreaker_pick.tieBreakerYards if tiebreaker_pick else None
            }
            candidates.append(candidate)
    
    return candidates


@require_http_methods(["POST"])
def submit_manual_pick(request):
    return legacy_commissioner_json_denial(request)


@require_http_methods(["GET"])
def get_user_picks(request):
    return legacy_commissioner_json_denial(request)


def _safe_internal_redirect(request, url, require_path=False):
    """Return ``url`` when it points back at this site, else the lobby.

    Both notification views redirect to a caller-influenced URL -- a Referer
    header in one case, a stored producer-written path in the other -- so both
    must be validated or they become open redirects.

    ``url_has_allowed_host_and_scheme`` alone isn't enough: a bare slug like
    ``"foo"`` has no netloc or scheme, so it passes that check, but Django's
    ``redirect()``/``resolve_url`` then treats a string with no ``/`` or ``.``
    in it as a URL *name* and calls ``reverse("foo")`` -- which 500s with
    ``NoReverseMatch`` instead of redirecting.

    ``require_path=True`` rejects anything that doesn't look like a path, and
    both call sites need it. The stored ``url`` is producer-written, and the
    Referer is a plain header: a browser only ever sends an absolute URL (which
    always contains a ``/``), but a scripted request can send whatever it likes,
    so without this an authenticated caller could 500 the endpoint at will.
    """
    if (
        url
        and (not require_path or '/' in url)
        and url_has_allowed_host_and_scheme(
            url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        )
    ):
        return url
    return reverse('index')


@login_required
@require_http_methods(["POST"])
def notifications_mark_all_read(request):
    """Clear the navbar badge by stamping every unread row for this user."""
    Notification.objects.unread_for(request.user).update(read_at=timezone.now())
    return redirect(
        _safe_internal_redirect(
            request, request.META.get('HTTP_REFERER'), require_path=True,
        )
    )


@login_required
def notification_open(request, notification_id):
    """Mark one notification read, then send the user where it points."""
    notification = get_object_or_404(
        Notification, pk=notification_id, recipient=request.user,
    )
    notification.mark_read()
    return redirect(
        _safe_internal_redirect(request, notification.url, require_path=True)
    )
