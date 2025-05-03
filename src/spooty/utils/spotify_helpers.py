import os
import time
import secrets
import hashlib
from typing import Optional, List, Dict, Tuple
from functools import lru_cache
import logging
from datetime import datetime, timedelta
import requests
import pandas as pd
import streamlit as st
from spotipy import Spotify  # type: ignore
from spotipy.oauth2 import SpotifyOAuth, SpotifyOauthError  # type: ignore
import concurrent.futures
import gzip
import io
from cryptography.fernet import Fernet
from spooty.utils.logging_setup import get_logger

# Get logger for this module
logger = get_logger(__name__)

# Constants for batch processing
BATCH_SIZE = 50
API_RATE_LIMIT_DELAY = 1.0  # seconds

# Security constants
MAX_AUTH_ATTEMPTS = 3
AUTH_TIMEOUT = 300  # 5 minutes
RATE_LIMIT_WINDOW = 60  # 1 minute
MAX_REQUESTS_PER_WINDOW = 50

# Fernet encryption key (should be stored securely in production)
FERNET_KEY = os.environ.get('SPOOTY_FERNET_KEY') or (st.secrets["encryption_key"] if hasattr(st, 'secrets') and "encryption_key" in st.secrets else None)
if not FERNET_KEY:
    # Generate a key for development if not set
    FERNET_KEY = Fernet.generate_key()
fernet = Fernet(FERNET_KEY)

# Audit logging helper
def log_audit_event(event_type: str, details: str):
    audit_logger = logging.getLogger('audit')
    if not getattr(audit_logger, '_handler_set', False):
        handler = logging.FileHandler('logs/audit.log', encoding='utf-8')
        formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
        handler.setFormatter(formatter)
        audit_logger.addHandler(handler)
        audit_logger.setLevel(logging.INFO)
        audit_logger._handler_set = True
    audit_logger.info(f"{event_type}: {details}")

# Initialize rate limiting
def rate_limit():
    """Implement rate limiting for API calls."""
    if 'request_timestamps' not in st.session_state:
        st.session_state.request_timestamps = []
    current_time = time.time()
    window_start = current_time - RATE_LIMIT_WINDOW
    # Remove old timestamps
    st.session_state.request_timestamps = [
        ts for ts in st.session_state.request_timestamps if ts > window_start
    ]
    # Check if we've exceeded the rate limit
    if len(st.session_state.request_timestamps) >= MAX_REQUESTS_PER_WINDOW:
        sleep_time = window_start + RATE_LIMIT_WINDOW - current_time
        if sleep_time > 0:
            time.sleep(sleep_time)
    # Add current timestamp
    st.session_state.request_timestamps.append(current_time)

def generate_state_token():
    """Generate a secure state token for OAuth."""
    return secrets.token_urlsafe(32)

def verify_state_token(state: str) -> bool:
    """Verify the OAuth state token."""
    logger.info(f"Verifying state token - Stored: {st.session_state.get('oauth_state')}, Received: {state}")
    return bool(state and state == st.session_state.get('oauth_state'))

def clear_spotify_credentials():
    """
    Securely clears Spotify credentials and session data.
    """
    try:
        # Remove cache file if it exists
        if os.path.exists(".cache"):
            os.remove(".cache")
        # Clear sensitive session data
        for key in ['sp', 'code', 'oauth_state', 'request_timestamps']:
            if key in st.session_state:
                del st.session_state[key]
        # Clear query parameters
        st.query_params.clear()
        logger.info("Successfully cleared Spotify credentials")
        return True
    except Exception as e:
        logger.error(f"Error clearing credentials: {str(e)}")
        return False

def authenticate_spotify() -> Optional[Spotify]:
    """
    Enhanced Spotify OAuth authentication with improved security.
    """
    # Check authentication attempts
    if 'auth_attempts' not in st.session_state:
        st.session_state.auth_attempts = 0
    if st.session_state.auth_attempts >= MAX_AUTH_ATTEMPTS:
        st.error("Too many authentication attempts. Please try again later.")
        return None
    # Retrieve Spotify app credentials from Streamlit secrets
    try:
        CLIENT_ID = st.secrets.spotify_app["CLIENT_ID"]
        CLIENT_SECRET = st.secrets.spotify_app["CLIENT_SECRET"]
        REDIRECT_URI = st.secrets.spotify_app["REDIRECT_URI"]
    except Exception as e:
        logger.error(f"Error retrieving Spotify credentials: {str(e)}")
        st.error("Error retrieving Spotify credentials. Please check your configuration.")
        return None
    # Define the scope of permissions for Spotify access
    scopes = [
        "playlist-read-private",
        "playlist-read-collaborative",
        "playlist-modify-private",
        "playlist-modify-public",
        "user-library-read",
    ]
    SCOPE = " ".join(scopes)
    # Initialize Spotify OAuth manager with state token
    auth_manager = SpotifyOAuth(
        CLIENT_ID,
        CLIENT_SECRET,
        REDIRECT_URI,
        open_browser=True,
        scope=SCOPE,
        state=st.session_state.get('oauth_state', generate_state_token()),  # Use existing or new state token
        show_dialog=True
    )
    try:
        # Increment authentication attempts
        st.session_state.auth_attempts += 1
        # Check for authorization code
        if st.session_state.get("code"):
            # Verify state token
            received_state = st.session_state.get("received_state", "")
            if not verify_state_token(received_state):
                logger.error("State token verification failed")
                st.error("Invalid state token. Please try again.")
                clear_spotify_credentials()  # Clear credentials on state verification failure
                return None
            # Get token with rate limiting
            rate_limit()
            token_info = auth_manager.get_access_token(st.session_state["code"])
        else:
            # Get cached token
            token_info = auth_manager.get_cached_token()
        if not token_info:
            # Send user to auth with state token
            auth_url = auth_manager.get_authorize_url()
            logger.info(f"Generated auth URL with state: {st.session_state.get('oauth_state')}")
            st.warning("To Use App, Authorize Access to Your Spotify Data")
            st.markdown(f"Click [here]({auth_url}) to authorize.")
            return None
        # Reset authentication attempts on success
        st.session_state.auth_attempts = 0
        # Token will be automatically refreshed if it is expired
        log_audit_event("AUTH_SUCCESS", "User authenticated with Spotify.")
        return Spotify(auth_manager=auth_manager)
    except SpotifyOauthError as e:
        st.error(f"Authentication error: {e}")
        log_audit_event("AUTH_FAILURE", f"Spotify OAuth error: {e}")
        if "Authorization code expired" in str(e):
            st.warning("Your authorization code has expired. Please re-authenticate.")
            auth_url = auth_manager.get_authorize_url()
            st.markdown(f"Click [here]({auth_url}) to re-authenticate.")
        return None

@st.cache_data(ttl=3600)  # Cache for 1 hour
def get_playlists(
    _sp: Spotify,
    user_filter: Optional[str] = None,
    collaborative_filter: Optional[bool] = None,
    name_prefix: Optional[str] = None,
) -> pd.DataFrame:
    """
    Fetch user's Spotify playlists with optional filtering and improved caching.
    """
    logger.info("Fetching playlists with filters: user=%s, collaborative=%s, prefix=%s",
                user_filter, collaborative_filter, name_prefix)
    
    # Fetch all playlists for the user with pagination and progress tracking
    all_playlists = []
    playlists = _sp.current_user_playlists()
    total_playlists = playlists.get('total', 0)
    processed = 0
    
    progress_bar = st.progress(0)
    status_text = st.empty()
    
    while playlists:
        all_playlists.extend(playlists["items"])
        processed += len(playlists["items"])
        progress = processed / total_playlists
        progress_bar.progress(progress)
        status_text.text(f"Processing {processed}/{total_playlists} playlists...")
        
        playlists = _sp.next(playlists) if playlists["next"] else None
        time.sleep(API_RATE_LIMIT_DELAY)

    progress_bar.empty()
    status_text.empty()

    # Convert list of playlists to DataFrame
    df_playlists = pd.DataFrame(all_playlists)

    # Define filters based on function parameters
    filters = {
        "owner": lambda x: (
            x.get("display_name") == user_filter if user_filter else True
        ),
        "collaborative": lambda x: (
            x == collaborative_filter if collaborative_filter is not None else True
        ),
        "name": lambda x: x.startswith(name_prefix) if name_prefix else True,
    }

    # Apply filters to the DataFrame
    for key, filter_func in filters.items():
        df_playlists = df_playlists[df_playlists[key].apply(filter_func)]

    return df_playlists

# Helper for request queuing with retry and exponential backoff
def spotify_api_call_with_retry(api_func, *args, max_retries=5, initial_delay=0.5, **kwargs):
    delay = initial_delay
    for attempt in range(max_retries):
        try:
            return api_func(*args, **kwargs)
        except Exception as e:
            # Check for rate limit or transient errors
            if hasattr(e, 'http_status') and e.http_status == 429:
                logger.warning(f"Rate limit hit. Retrying in {delay} seconds...")
                time.sleep(delay)
                delay *= 2  # Exponential backoff
            else:
                logger.error(f"API call failed: {e}")
                raise
    raise Exception(f"API call failed after {max_retries} retries.")

# Helper for compressing and decompressing DataFrames with encryption
def compress_df(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode='wb') as f:
        df.to_parquet(f)
    compressed = buf.getvalue()
    encrypted = fernet.encrypt(compressed)
    return encrypted

def decompress_df(data: bytes) -> pd.DataFrame:
    decrypted = fernet.decrypt(data)
    buf = io.BytesIO(decrypted)
    with gzip.GzipFile(fileobj=buf, mode='rb') as f:
        return pd.read_parquet(f)

@st.cache_data(ttl=3600)
def pull_tracks(_sp: Spotify, playlist_df: pd.DataFrame, compress: bool = True) -> pd.DataFrame:
    """
    Pull track data for each playlist with parallel processing, request queuing, progress tracking, and optional compression.
    """
    logger.info("Starting track pull with cache TTL=3600s")
    logger.info("Pulling tracks for %d playlists", len(playlist_df))
    
    progress_bar = st.progress(0)
    status_text = st.empty()
    total_playlists = len(playlist_df)
    tracks_dfs = [None] * total_playlists

    def fetch_tracks(i_playlist):
        i, playlist_id = i_playlist
        try:
            track_data = spotify_api_call_with_retry(_sp.playlist_tracks, playlist_id)
            tracks = pd.DataFrame([track["track"] for track in track_data["items"]])
            tracks["artist_name"] = tracks["artists"].apply(lambda x: x[0]["name"])
            tracks["artist_id"] = tracks["artists"].apply(lambda x: x[0]["id"])
            tracks = tracks[["artist_name", "artist_id", "name", "id"]]
            tracks.rename(columns={"name": "track_name", "id": "track_id"}, inplace=True)
            tracks["playlist_id"] = playlist_id
            return i, tracks
        except Exception as e:
            logger.error(f"Error processing playlist {playlist_id}: {str(e)}")
            st.warning(f"Error processing playlist {playlist_id}. Skipping...")
            return i, None

    with concurrent.futures.ThreadPoolExecutor() as executor:
        futures = {executor.submit(fetch_tracks, (i, pid)): i for i, pid in enumerate(playlist_df["playlist_id"])}
        for count, future in enumerate(concurrent.futures.as_completed(futures)):
            i, tracks = future.result()
            tracks_dfs[i] = tracks
            progress = (count + 1) / total_playlists
            progress_bar.progress(progress)
            status_text.text(f"Processing playlist {count + 1}/{total_playlists}")

    progress_bar.empty()
    status_text.empty()
    tracks_dfs = [df for df in tracks_dfs if df is not None]
    result_df = pd.concat(tracks_dfs, ignore_index=True)
    if compress:
        return compress_df(result_df)
    return result_df


def _process_artist_batch(_sp: Spotify, batch_ids: List[str]) -> List[Tuple[str, str, List[str]]]:
    """Helper function to process a batch of artist IDs"""
    if not batch_ids:
        logger.warning("Empty batch of artist IDs received")
        return []
        
    try:
        result = _sp.artists(batch_ids)
        if not result or not isinstance(result, dict) or "artists" not in result:
            logger.error("Invalid response from Spotify API")
            return []
            
        artist_data = result.get("artists", [])
        if not isinstance(artist_data, list):
            logger.error(f"Artists data is not a list: {type(artist_data)}")
            return []
            
        processed_artists = []
        for artist in artist_data:
            try:
                if not artist or not isinstance(artist, dict):
                    logger.warning(f"Invalid artist data: {artist}")
                    continue
                    
                # Check for required fields
                artist_id = artist.get("id")
                artist_name = artist.get("name")
                if not artist_id or not artist_name:
                    logger.warning(f"Missing required fields in artist data: {artist}")
                    continue
                    
                # Ensure genres is a list
                genres = artist.get("genres", [])
                if not isinstance(genres, list):
                    logger.warning(f"Invalid genres data for artist {artist_name}: {genres}")
                    genres = []
                    
                processed_artists.append((
                    artist_id,
                    artist_name,
                    genres
                ))
            except Exception as e:
                logger.error(f"Error processing individual artist: {str(e)}")
                continue
                
        return processed_artists
        
    except Exception as e:
        logger.error(f"Error processing artist batch: {str(e)}")
        return []

@st.cache_data(ttl=3600)
def pull_artist_and_genre(_sp: Spotify, tracks: pd.DataFrame, compress: bool = True) -> pd.DataFrame:
    """
    Pull artist and genre data using track information with parallel processing, request queuing, progress tracking, and optional compression.
    """
    if tracks.empty:
        logger.warning("No tracks provided for artist and genre processing")
        return pd.DataFrame(columns=["artist_id", "artist_name", "genres"])
        
    logger.info("Pulling artist and genre data for %d tracks", len(tracks))
    
    unique_artist_ids = tracks["artist_id"].unique()
    total_artists = len(unique_artist_ids)
    progress_bar = st.progress(0)
    status_text = st.empty()
    processed_artists_data = [None] * ((len(unique_artist_ids) + BATCH_SIZE - 1) // BATCH_SIZE)

    def fetch_artist_batch(args):
        idx, batch_ids = args
        try:
            artist_data = spotify_api_call_with_retry(_sp.artists, batch_ids)["artists"]
            batch_result = [[artist["id"], artist["name"], artist["genres"]] for artist in artist_data]
            return idx, batch_result
        except Exception as e:
            logger.error(f"Error processing artist batch: {str(e)}")
            st.warning(f"Error processing artist batch. Some data may be missing.")
            return idx, []

    batches = [(i, unique_artist_ids[i:i+BATCH_SIZE]) for i in range(0, len(unique_artist_ids), BATCH_SIZE)]
    with concurrent.futures.ThreadPoolExecutor() as executor:
        futures = {executor.submit(fetch_artist_batch, batch): batch[0] for batch in batches}
        for count, future in enumerate(concurrent.futures.as_completed(futures)):
            idx, batch_result = future.result()
            processed_artists_data[idx // BATCH_SIZE] = batch_result
            progress = min((count + 1) * BATCH_SIZE / total_artists, 1.0)
            progress_bar.progress(progress)
            status_text.text(f"Processing artists {min((count + 1) * BATCH_SIZE, total_artists)}/{total_artists}")

    progress_bar.empty()
    status_text.empty()
    flat_data = [item for sublist in processed_artists_data if sublist for item in sublist]
    result_df = pd.DataFrame(flat_data, columns=["artist_id", "artist_name", "genres"])
    if compress:
        return compress_df(result_df)
    return result_df


def set_playlist_public_status(_sp, playlist_id, playlist_name, is_public):
    """
    Set the public/private status of a Spotify playlist.

    Args:
        playlist_id (str): The Spotify ID of the playlist.
        is_public (bool): True to make the playlist public, False to make it private.

    Returns:
        bool: True if the operation was successful, False otherwise.
    """
    access_token = _sp.auth_manager.get_access_token(as_dict=False)
    url = f'https://api.spotify.com/v1/playlists/{playlist_id}'
    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json'
    }
    payload = {
        'public': is_public
    }

    response = requests.put(url, headers=headers, json=payload)

    if response.status_code == 200:
        st.toast((f"Playlist '{playlist_name} ({playlist_id})' privacy status updated "
                 f"successfully."))
        log_audit_event("PLAYLIST_PRIVACY_CHANGE", f"Playlist '{playlist_name}' ({playlist_id}) set to {'public' if is_public else 'private'}.")
    else:
        st.toast((f"Failed to update playlist '{playlist_name} ({playlist_id})' privacy"
                  f" status. Status code: {response.status_code}"), icon="🚨")
        log_audit_event("PLAYLIST_PRIVACY_CHANGE_FAIL", f"Failed to update playlist '{playlist_name}' ({playlist_id}) to {'public' if is_public else 'private'}. Status: {response.status_code}")


def create_sample_playlist(
    _sp: Spotify, user_id: str, df: pd.DataFrame, genre: str
) -> str:
    """
    Create a new playlist in Spotify and add the selected tracks.

    Args:
        _sp (Spotify): Authenticated Spotify client.
        user_id (str): Spotify user ID.
        df (pd.DataFrame): DataFrame containing track information.
        genre (str): Genre of the playlist.

    Returns:
        str: Snapshot ID of the newly created playlist.
    """
    playlist_name = f"Sample Playlist - {genre}"
    playlist_description = f"A playlist created from selected tracks of genre {genre}."
    new_playlist = _sp.user_playlist_create(
        user_id, playlist_name, description=playlist_description
    )
    playlist_id = new_playlist["id"]
    track_ids = df["track_id"].tolist()
    _sp.user_playlist_add_tracks(user_id, playlist_id, track_ids)
    return playlist_id


@st.cache_data
def process_library_data(_sp: Spotify) -> pd.DataFrame:
    """
    Process the user's Spotify library data by:
    1. Fetching all playlists
    2. Extracting tracks from each playlist
    3. Getting artist and genre information
    4. Combining all data into a single DataFrame

    This is a potentially long-running operation that:
    - Respects Spotify API rate limits
    - Shows progress for each step
    - Caches results to avoid unnecessary reprocessing
    - Handles podcast-only playlists gracefully

    Args:
        _sp (Spotify): Authenticated Spotify client.

    Returns:
        pd.DataFrame: Combined DataFrame containing:
            - Track information (name, id)
            - Artist information (name, id)
            - Genre information
            - Playlist associations
    """
    logger.info("Starting full library data processing")
    playlists_df = get_playlists(_sp)
    tracks_df = pull_tracks(_sp, playlists_df)
    artist_genre_df = pull_artist_and_genre(_sp, tracks_df)
    combined_df = tracks_df.merge(artist_genre_df, on="artist_id", how="left")
    logger.info("Completed full library data processing")
    return combined_df


@st.cache_data
def get_liked_songs(_sp: Spotify) -> pd.DataFrame:
    """
    Fetch all of the user's liked songs from Spotify.

    Args:
        _sp (Spotify): Hashed authenticated Spotify client.

    Returns:
        pd.DataFrame: DataFrame containing liked songs information.
    """
    all_tracks = []
    results = _sp.current_user_saved_tracks(limit=50)
    
    while results:
        for item in results['items']:
            track = item['track']
            all_tracks.append({
                'track_id': track['id'],
                'track_name': track['name'],
                'artist_name': track['artists'][0]['name'],
                'artist_id': track['artists'][0]['id']
            })
        if results['next']:
            results = _sp.next(results)
        else:
            results = None
        time.sleep(0.1)  # Small delay to prevent rate limiting
    
    return pd.DataFrame(all_tracks)


def sync_playlist_with_liked_songs(
    _sp: Spotify,
    source_playlist_id: str,
    destination_playlist_id: Optional[str] = None,
    destination_playlist_name: Optional[str] = None,
    user_id: Optional[str] = None
) -> str:
    """
    Sync a playlist with liked songs, creating a new playlist or updating an existing one.

    Args:
        _sp (Spotify): Authenticated Spotify client.
        source_playlist_id (str): ID of the source playlist.
        destination_playlist_id (Optional[str]): ID of the destination playlist. If None, a new playlist will be created.
        destination_playlist_name (Optional[str]): Name for the new playlist if creating one.
        user_id (Optional[str]): Spotify user ID. Required if creating a new playlist.

    Returns:
        str: ID of the destination playlist.
    """
    # Get source playlist tracks
    source_tracks = []
    results = _sp.playlist_tracks(source_playlist_id)
    while results:
        source_tracks.extend([item['track']['id'] for item in results['items']])
        if results['next']:
            results = _sp.next(results)
        else:
            results = None
        time.sleep(0.1)

    # Get liked songs
    liked_songs = get_liked_songs(_sp)
    liked_track_ids = set(liked_songs['track_id'].tolist())

    # Filter source tracks to only those that are liked
    tracks_to_add = [track_id for track_id in source_tracks if track_id in liked_track_ids]

    # If no destination playlist is specified, create a new one
    if not destination_playlist_id:
        if not user_id or not destination_playlist_name:
            raise ValueError("user_id and destination_playlist_name are required when creating a new playlist")
        
        # Create new playlist
        new_playlist = _sp.user_playlist_create(
            user_id,
            destination_playlist_name,
            description=f"Playlist created from {source_playlist_id} containing only liked songs"
        )
        destination_playlist_id = new_playlist['id']
    else:
        # Get existing tracks in destination playlist
        existing_tracks = []
        results = _sp.playlist_tracks(destination_playlist_id)
        while results:
            existing_tracks.extend([item['track']['id'] for item in results['items']])
            if results['next']:
                results = _sp.next(results)
            else:
                results = None
            time.sleep(0.1)
        
        # Remove tracks that are already in the destination playlist
        tracks_to_add = [track_id for track_id in tracks_to_add if track_id not in existing_tracks]

    # Add tracks to destination playlist in batches of 100 (Spotify API limit)
    for i in range(0, len(tracks_to_add), 100):
        batch = tracks_to_add[i:i + 100]
        if batch:
            _sp.playlist_add_items(destination_playlist_id, batch)
            time.sleep(0.1)
    log_audit_event("PLAYLIST_SYNC", f"Synced playlist '{source_playlist_id}' to '{destination_playlist_id}'. Tracks added: {len(tracks_to_add)}.")
    return destination_playlist_id
