from flask import session

from .session_authorization import current_session_user


def get_session_user_context():
    """Return the current session authentication state and resolved affiliations."""
    authenticated = session.get("authenticated", False)
    email = session.get("user_email")
    affiliations = []
    if authenticated:
        affiliations = current_session_user()['affiliations']
    return {
        "authenticated": authenticated,
        "email": email,
        "affiliations": affiliations,
    }
