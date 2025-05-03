import streamlit as st
import time
from datetime import datetime, timedelta
from spooty.utils.spotify_helpers import (
    authenticate_spotify,
    clear_spotify_credentials,
)

# Setting config
st.set_page_config(
    page_title="Spooty Homepage",
    page_icon="🏠",
    initial_sidebar_state="expanded",
)

# Capture query parameters early in the script
params = st.query_params
code = params.get("code", "")
st.session_state["code"] = code

# Display welcome message
st.title("Welcome to Spooty!")

# Session timeout settings
SESSION_TIMEOUT_MINUTES = 30
now = datetime.now()
if "last_activity" in st.session_state:
    last_activity = st.session_state["last_activity"]
    if isinstance(last_activity, float):
        last_activity = datetime.fromtimestamp(last_activity)
    if now - last_activity > timedelta(minutes=SESSION_TIMEOUT_MINUTES):
        clear_spotify_credentials()
        st.session_state["last_activity"] = now
        st.warning(f"Session expired after {SESSION_TIMEOUT_MINUTES} minutes of inactivity. Please re-authenticate.")
        st.stop()
else:
    st.session_state["last_activity"] = now
# Update last activity on every interaction
st.session_state["last_activity"] = now

# Display Spotify authentication status and related options
with st.container():
    cols = st.columns(2)

    # In the left column, handle starting/finishing authentication
    with cols[0]:
        if "sp" not in st.session_state or st.session_state["sp"] is None:
            st.session_state["sp"] = authenticate_spotify()
            if st.session_state["sp"]:
                st.query_params.clear()
                st.success("You've authenticated with Spotify!")
        elif st.session_state.get("sp"):
            st.success("You're authenticated with Spotify!")

    # In right column, handle clearing credentials
    with cols[1]:
        sp = st.session_state.get("sp")
        if sp:
            st.info("Click Below to Remove App's Access to Your Spotify Data")
            if st.button("Clear"):
                # Clear creds
                clear_spotify_credentials()
                # Rerun app
                st.rerun()
