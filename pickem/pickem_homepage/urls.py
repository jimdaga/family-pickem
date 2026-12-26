from django.urls import path, re_path, include
from django.contrib.auth.views import LogoutView
from . import views
from . import live_views
from . import email_assets

from django.conf import settings
from django.conf.urls.static import static

urlpatterns = [
    path('', views.index, name='index'),
    path('email/pickem-logo.png', email_assets.email_logo, name='email_logo'),
    path('public/', views.public_home, name='public_home'),
    path('about/', views.public_info, {'page': 'about'}, name='public_about'),
    path('contact/', views.public_info, {'page': 'contact'}, name='public_contact'),
    path('terms/', views.public_info, {'page': 'terms'}, name='public_terms'),
    path('privacy/', views.public_info, {'page': 'privacy'}, name='public_privacy'),
    path('leaderboard/', views.global_leaderboard, name='global_leaderboard'),
    path('onboarding/', views.onboarding, name='onboarding'),
    path('choose-username/', views.choose_username, name='choose_username'),
    path('families/create/', views.create_family, name='create_family'),
    path('families/join/', views.join_family, name='join_family'),
    path('families/', views.family_picker, name='family_picker'),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/',
        views.family_pool_home,
        name='family_pool_home',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/',
        views.family_pool_admin,
        name='family_pool_admin',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/settings/',
        views.family_pool_admin_settings,
        name='family_pool_admin_settings',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/settings/delete-family/',
        views.family_pool_admin_delete_family,
        name='family_pool_admin_delete_family',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/banners/',
        views.family_pool_admin_banners,
        name='family_pool_admin_banners',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/lobby-messages/',
        views.family_pool_admin_publications,
        name='family_pool_admin_publications',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/members/',
        views.family_pool_admin_members,
        name='family_pool_admin_members',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/members/update/',
        views.family_pool_admin_member_update,
        name='family_pool_admin_member_update',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/invites/',
        views.family_pool_admin_invites,
        name='family_pool_admin_invites',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/invites/<int:invitation_id>/revoke/',
        views.family_pool_admin_invite_revoke,
        name='family_pool_admin_invite_revoke',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/invites/<int:invitation_id>/replace/',
        views.family_pool_admin_invite_replace,
        name='family_pool_admin_invite_replace',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/picks/',
        views.family_pool_admin_picks,
        name='family_pool_admin_picks',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/picks/user-picks/',
        views.family_pool_admin_pick_user_picks,
        name='family_pool_admin_pick_user_picks',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/payments/',
        views.family_pool_admin_payments,
        name='family_pool_admin_payments',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/admin/winners/',
        views.family_pool_admin_winners,
        name='family_pool_admin_winners',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/invites/create/',
        views.create_family_invite,
        name='create_family_invite',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/picks/',
        views.tenant_submit_game_picks,
        name='family_pool_game_picks',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/picks/edit/',
        views.tenant_edit_game_pick,
        name='family_pool_edit_game_pick',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/scores/',
        views.tenant_scores,
        name='family_pool_scores',
    ),
    re_path(
        r'^families/(?P<family_slug>[-a-zA-Z0-9_]+)/pools/(?P<pool_slug>[-a-zA-Z0-9_]+)/scores/competition/(?P<competition>[0-9]+)/season/(?P<gameseason>[0-9]+)/week/(?P<week>[0-9]+)$',
        views.tenant_scores_long,
        name='family_pool_scores_long',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/standings/',
        views.tenant_standings,
        name='family_pool_standings',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/rules/',
        views.tenant_rules,
        name='family_pool_rules',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/players/',
        views.tenant_players,
        name='family_pool_players',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/user/<int:user_id>/',
        views.tenant_user_profile,
        name='family_pool_user_profile',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/messages/',
        views.tenant_messages,
        name='family_pool_messages',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/message-board/create-post/',
        views.tenant_create_post,
        name='family_pool_create_post',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/message-board/create-comment/',
        views.tenant_create_comment,
        name='family_pool_create_comment',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/message-board/vote-post/',
        views.tenant_vote_post,
        name='family_pool_vote_post',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/message-board/vote-comment/',
        views.tenant_vote_comment,
        name='family_pool_vote_comment',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/message-board/comments/<int:post_id>/',
        views.tenant_get_post_comments,
        name='family_pool_get_post_comments',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/message-board/posts/<int:post_id>/edit/',
        views.tenant_edit_post,
        name='family_pool_edit_post',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/message-board/posts/<int:post_id>/delete/',
        views.tenant_delete_post,
        name='family_pool_delete_post',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/message-board/comments/<int:comment_id>/edit/',
        views.tenant_edit_comment,
        name='family_pool_edit_comment',
    ),
    path(
        'families/<slug:family_slug>/pools/<slug:pool_slug>/message-board/comments/<int:comment_id>/delete/',
        views.tenant_delete_comment,
        name='family_pool_delete_comment',
    ),
    path('invites/<str:invite_code>/', views.accept_invite_link, name='accept_invite_link'),
    path('scores/', views.scores, name='scores'),
    path('events/scores/', live_views.live_scores_events, name='live_scores_events'),
    path('events/standings/', live_views.live_standings_events, name='live_standings_events'),
    path('standings/', views.standings, name='standings'),
    path('rules/', views.rules, name='rules'),
    path('accounts/signup/', views.account_signup_google_only, name='account_signup'),
    path('accounts/inactive/', views.account_inactive, name='account_inactive'),
    # Sign-in is Google-only, so allauth's local-account email/password pages
    # are closed: they send mail through Django's email backend, which is not
    # configured (Sentry PYTHON-DJANGO-19). Unnamed and listed before the
    # include, so allauth's URL names still reverse but resolve here.
    re_path(
        r'^accounts/(?:email|confirm-email|password)/',
        views.account_local_page_disabled,
    ),
    path('accounts/', include('allauth.urls')),
    # POST-only: logout via GET is deprecated (removed in Django 5) and would
    # let third-party pages log users out (CSRF).
    path('logout', LogoutView.as_view(http_method_names=['post', 'options']), name='logout'),
    re_path(
        r'^scores/competition/(?P<competition>[0-9]+)/season/(?P<gameseason>[0-9]+)/week/(?P<week>[0-9]+)$', views.scores_long, name='scores_long'),
    path('picks/', views.submit_game_picks, name='game_picks'),
    path('picks/edit/', views.edit_game_pick, name='edit_game_pick'),
    path('profile/', views.profile, name='profile'),
    path('user/<int:user_id>/', views.user_profile, name='user_profile'),
    path('check-username/', views.check_username, name='check_username'),
    path('toggle-theme/', views.toggle_theme, name='toggle_theme'),
    
    # Message Board URLs
    path('message-board/create-post/', views.create_post, name='create_post'),
    path('message-board/create-comment/', views.create_comment, name='create_comment'),
    path('message-board/vote-post/', views.vote_post, name='vote_post'),
    path('message-board/vote-comment/', views.vote_comment, name='vote_comment'),
    path('message-board/comments/<int:post_id>/', views.get_post_comments, name='get_post_comments'),
    path('message-board/posts/<int:post_id>/edit/', views.edit_post, name='edit_post'),
    path('message-board/posts/<int:post_id>/delete/', views.delete_post, name='delete_post'),
    path('message-board/comments/<int:comment_id>/edit/', views.edit_comment, name='edit_comment'),
    path('message-board/comments/<int:comment_id>/delete/', views.delete_comment, name='delete_comment'),
    
    # Commissioner URLs
    path('commissioners/', views.commissioners, name='commissioners'),
    path('commissioners/set-week-winner/', views.set_week_winner, name='set_week_winner'),
    path('commissioners/manage-banner/', views.manage_banner, name='manage_banner'),
    path('commissioners/deactivate-banner/', views.deactivate_banner, name='deactivate_banner'),
    path('commissioners/submit-manual-pick/', views.submit_manual_pick, name='submit_manual_pick'),
    path('commissioners/get-user-picks/', views.get_user_picks, name='get_user_picks'),

    # Notification URLs
    path('notifications/mark-read/', views.notifications_mark_all_read, name='notifications_mark_all_read'),
    path('notifications/<int:notification_id>/go/', views.notification_open, name='notification_open'),
]
