import streamlit as st
import pandas as pd
from typing import List, Optional
from spooty.utils.spotify_helpers import create_sample_playlist, refresh_data, log_audit_event

# Get logger for this module
logger = get_logger(__name__)

def flatten_genres(genres_list: List[str]) -> str:
    """Convert a list of genres into a single string for searching."""
    return " ".join(genres_list) if genres_list else ""

def validate_dataframe(df: pd.DataFrame) -> Optional[str]:
    """
    Validate the DataFrame has all required columns and data.
    Returns an error message if validation fails, None if successful.
    """
    required_columns = ["track_id", "track_name", "artist_name", "genres"]
    missing_columns = [col for col in required_columns if col not in df.columns]
    if missing_columns:
        return f"Missing required columns: {', '.join(missing_columns)}"
    
    if df.empty:
        return "No music data found in your library"
        
    if df["genres"].isna().all():
        return "No genre information found in your library"
        
    return None

# Init Spotify Client
sp = st.session_state["sp"]

# Grab user_id, used for creating playlists
try:
    user_id = sp.me()["id"]
except Exception as e:
    st.error(f"Failed to get user info: {str(e)}")
    log_audit_event("USER_INFO_EXCEPTION", f"Exception getting user info: {e}")
    st.stop()

# Pull down playlist, track, and genre data (uses cache if possible)
try:
    df = refresh_data(sp)
except Exception as e:
    st.error(f"Failed to refresh data: {str(e)}")
    log_audit_event("REFRESH_DATA_EXCEPTION", f"Exception refreshing data: {e}")
    st.stop()

# Allow user input
selected_genre = st.selectbox(
    "Select a genre:", df.genres.sort_values().unique(), index=0
)
selected_sample_size = int(st.number_input("How many songs?", min_value=1))

# Filter data based on user input
if selected_genre is not None:
    sample_df = df.loc[df["genres"].str.contains(selected_genre, na=False), :]
else:
    sample_df = df.copy()  # Handle case where genre is not selected
sample_df = sample_df.drop_duplicates(subset="track_id")
pop_size = sample_df.shape[0]

# Pull as many records as possible when sample size is too high
if selected_sample_size >= pop_size:
    used_sample_size = pop_size
    st.write("## Used all available songs")
else:
    used_sample_size = selected_sample_size
    st.write("## Used a sample of available songs")
display_df = sample_df.sample(n=used_sample_size, replace=False).reset_index(drop=True)

# Add re-roll button
if st.button("Re-Roll"):
    st.rerun()

# Show user track names
st.dataframe(display_df.loc[:, ["track_name"]], use_container_width=True)

# If pressed, create playlists from this sample
if st.button("Save Sample as Playlist"):
    if selected_genre is not None:
        try:
            snapshot_id = create_sample_playlist(sp, user_id, display_df, selected_genre)
            st.write(f"Snapshot ID: {snapshot_id}")
            log_audit_event("PLAYLIST_CREATE", f"User {user_id} created sample playlist for genre '{selected_genre}' with {len(display_df)} tracks.")
        except Exception as e:
            st.error(f"Failed to create playlist: {str(e)}")
            log_audit_event("PLAYLIST_CREATE_EXCEPTION", f"Exception creating sample playlist: {e}")
    else:
        st.error("Please select a genre before saving the playlist.")
