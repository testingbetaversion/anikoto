
try:
    from curl_cffi import requests
except ImportError:
    import requests
import argparse
# from pydoc import html
import sys
from importlib.metadata import PackageNotFoundError, version as package_version
from traceback import format_exc
from langcodes import Language
import logging
import os
import datetime
import re
from bs4 import BeautifulSoup
import base64
import yt_dlp
import subprocess
from urllib.parse import urlparse
import m3u8
import json 
import time
import hmac
from urllib.parse import parse_qs, quote, urljoin, urlsplit, unquote
import requests as another_request
if __package__:
    from .reliable_download import download_hls
else:
    from reliable_download import download_hls

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import padding

import hashlib
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

class CustomFormatter(logging.Formatter):
    COLORS = {
        'DEBUG': '\033[31m',      # Red
        'INFO': '\033[32m',       # Green
        'WARNING': '\033[36m',    # Cyan
        'ERROR': '\033[33m',      # Yellow
        'CRITICAL': '\033[31m\033[47m\033[1m',  # Red text on white background, bold
    }
    RESET = '\033[0m'  # Reset to default color

    def format(self, record):
        log_color = self.COLORS.get(record.levelname, '')
        reset_color = self.RESET
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        process_id = os.getpid()
        log_message = f"{log_color}{timestamp}:{process_id}:{record.levelname}:{record.name}:{reset_color}{log_color}{record.getMessage()}{reset_color}"
        return log_message

def configure_logging():
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(CustomFormatter())
    logger.addHandler(console_handler)    


configure_logging()


def clean_name(name):
    name = re.sub(r'[\\/*?:"<>|]', '_', name)
    name = re.sub(r'\s+', ' ', name).strip()
    return name


def filer_segments(manifest, referer, title, number,args):
    resp = requests.get(manifest, headers={
                                        "referer": referer,
    })
    logging.info(f"Rewriting m3u8 manifest for E{number} {title} to remove garbage segments")
    if args.debug:
        print(resp.text)
    master = m3u8.loads(resp.text)

    variant = max(master.playlists, key=lambda p: p.stream_info.bandwidth)

    if args.quality:
        target = int(args.quality)
        variant = next(
            (
                p for p in master.playlists
                if p.stream_info.resolution
                and p.stream_info.resolution[1] == target
            ),
            None,
        )

        # variant = next((p for p in master.playlists if p.stream_info.resolution and p.stream_info.resolution[1] <= int(args.quality)), variant)
        if args.debug:
            logging.info(variant)

    media_url = manifest.rsplit("/", 1)[0] + "/" + variant.uri
    resp = requests.get(media_url, headers={
        "referer": referer,
    })
    media = m3u8.loads(resp.text)

    # filtered = [s for s in media.segments if "mt.nekostream.site" not in s.uri]
    filtered = []
    for segment in media.segments:
        if 'mt.nekostream.site' in segment.uri or 'vidtub.kotocdn.site' in segment.uri:

            key = bytes([105, 63, 76, 77, 84, 65, 120, 48, 81, 54, 44, 58, 125, 53, 48, 85, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])  # extracted from dev tool https://imgur.com/tysK51q
            iv = bytes([87, 48, 59, 50, 55, 84, 111, 97, 85, 112, 108, 95, 80, 37, 39, 99]) # extracted from dev tool https://imgur.com/a/Gc9dAs1
            network_string = segment.uri.split('/')[-1]
            if args.debug:
                print(f"Decrypting string: '{network_string}' from segment: {segment.uri}")
            normalized = network_string.replace('-', '+').replace('_', '/')
            missing_padding = len(normalized) % 4
            if missing_padding:
                normalized += '=' * (4 - missing_padding)
            ciphertext_bytes = base64.b64decode(normalized)
            cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
            decryptor = cipher.decryptor()
            decrypted_data = decryptor.update(ciphertext_bytes) + decryptor.finalize()
            
            try:
                unpadder = padding.PKCS7(128).unpadder()
                data = unpadder.update(decrypted_data) + unpadder.finalize()
                clean_url = data.decode('utf-8')
                logging.info(f"Decrypted URL: {clean_url}")
                segment.uri = clean_url
                filtered.append(segment)
            except ValueError as e:
                logging.error(f"Decryption/Unpadding error: {e}")
                if args.debug:
                    print(format_exc())
        else:
            filtered.append(segment)

    media.segments.clear()
    media.segments.extend(filtered)
    if args.debug:
        logging.info(media.dumps())



    files = {
        "reqtype": (None, "fileupload"),
        "fileToUpload": ("clean.m3u8", media.dumps(), "application/vnd.apple.mpegurl")
    }

    upload = another_request.post(
        "https://catbox.moe/user/api.php",
        files=files
    )
    
    direct_url = upload.text.strip()
    logging.info("Uploaded temporary m3u8")
    return direct_url



class ExtractionError(Exception):
    pass



def unpack_player_strings(script):
    """Statically decode the current player's XOR wrapper and string table.

    The wrapper encrypts an initializer beginning '(function(){function '.
    Recover its repeating XOR key from that known prefix, then decode the
    table. Never execute eval(), Function(), or any downloaded JavaScript.
    """
    wrapper_match = re.search(r"\breturn\s+eval\((" + JS_STRING + r")\)", script)
    object_match = re.match(r"\s*let\s+([\w$]+)\s*;", script)
    if not wrapper_match or not object_match:
        raise ExtractionError("Unrecognized obfuscated player wrapper.")
    wrapper = js_string(wrapper_match[1])
    payload_match = re.search(r"\}\)\((" + JS_STRING + r")\)\s*$", wrapper)
    if not payload_match:
        raise ExtractionError("Obfuscated player payload missing.")
    # JS decodeURI leaves reserved URI punctuation escaped.
    payload = re.sub(
        r"%[0-9a-fA-F]{2}",
        lambda m: m[0] if unquote(m[0]) in ";/?:@&=+$,#" else unquote(m[0]),
        js_string(payload_match[1]),
    )
    prefix = "(function(){function "
    known_key = [ord(a) ^ ord(b) for a, b in zip(payload, prefix)]
    decoded = None
    for size in range(1, len(known_key) // 2 + 1):
        if all(value == known_key[i % size] for i, value in enumerate(known_key)):
            candidate = "".join(chr(ord(c) ^ known_key[i % size]) for i, c in enumerate(payload))
            if candidate.startswith(prefix) and candidate.rstrip().endswith("})"):
                decoded = candidate
                break
    if decoded is None:
        raise ExtractionError("Player XOR wrapper format changed.")

    arrays = re.finditer(
        r"(?:let|const|var)\s+[\w$]+\s*=\s*(\[\s*(?:" + JS_STRING + r"\s*,?\s*)*\])",
        decoded,
    )
    table = None
    for array in arrays:
        entries = [js_string(m[0]) for m in re.finditer(JS_STRING, array[1])]
        for entry in entries:
            if len(entry) != len("AES-CBC"):
                continue
            mask = ord(entry[0]) ^ ord("A")
            if "".join(chr(ord(c) ^ mask) for c in entry) != "AES-CBC":
                continue
            candidate = ["".join(chr(ord(c) ^ mask) for c in value) for value in entries]
            if all(value in candidate for value in ("HMAC", "SHA-256", "importKey", "decrypt")):
                table = candidate
                break
        if table is not None:
            break
    if table is None:
        raise ExtractionError("Player crypto string table could not be decoded.")

    def lookup(match):
        index = int(match[1])
        if index >= len(table):
            raise ExtractionError("Player string-table index is out of range.")
        return json.dumps(table[index])

    return re.sub(re.escape(object_match[1]) + r"\.[\w$]+\((\d+)\)", lookup, script)


JS_STRING = r'"(?:\\.|[^"\\])*"'


def js_string(literal):
    """Decode a quoted JS string as data, including JS-only escape sequences."""
    escapes = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "0": "\0"}

    def replace(match):
        value = match[1]
        if value.startswith(("x", "u")) and len(value) > 1:
            return chr(int(value[1:], 16))
        if value in ("\n", "\r\n"):
            return ""
        return escapes.get(value, value)

    return re.sub(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|\r\n|[\s\S])", replace, literal[1:-1])

def player_parameters(script):
    """Read the public AES key/IV and CDN signing parameters, without eval()."""
    if "AES-CBC" not in script:
        script = unpack_player_strings(script)
    literal = "(" + JS_STRING + ")"
    separator = r"\s*(?:,|;\s*const\s+)\s*"
    pattern = (
        r"\bconst\s+[\w$]+\s*=\s*" + literal
        + separator + r"[\w$]+\s*=\s*" + literal
        + separator + r"[\w$]+\s*=\s*" + literal
        + separator + r"[\w$]+\s*=\s*(\d+)\s*;\s*function\s+[\w$]+\("
    )
    for match in re.finditer(pattern, script):
        nearby = script[match.end():match.end() + 12000]
        if "AES-CBC" in nearby and "HMAC" in nearby:
            key, iv, secret = (js_string(value) for value in match.groups()[:3])
            return key, iv, secret, int(match[4])
    raise ExtractionError("Player crypto parameters changed; update player_parameters().")

def signed_url(url, secret, ttl):
    if "token" in parse_qs(urlsplit(url).query):
        return url
    path = re.search(r"/([a-f0-9]{32})/([a-f0-9]{32})/", urlsplit(url).path, re.I)
    if path is None:
        raise ExtractionError("Unexpected CDN path; cannot reproduce the player's token.")
    expires = int(time.time()) + ttl
    message = f"{expires}|{path[1].lower()}/{path[2].lower()}".encode()
    signature = hmac.new(secret.encode(), message, hashlib.sha256).digest()
    encode = lambda value: base64.urlsafe_b64encode(value).decode().rstrip("=")
    token = encode(message) + "." + encode(signature)
    separator = "&" if urlsplit(url).query else "?"
    return url + separator + "token=" + quote(token)


def decrypt_source(encoded, key, iv):
    # The JS TextEncoder helper truncates/zero-pads the key to 32 bytes.
    key_bytes = key.encode("utf-8")[:32].ljust(32, b"\0")
    iv_bytes = iv.encode("utf-8")[:16].ljust(16, b"\0")
    encrypted = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    cipher = AES.new(key_bytes, AES.MODE_CBC, iv_bytes)
    return json.loads(unpad(cipher.decrypt(encrypted), AES.block_size).decode("utf-8"))

def download(url, referer, path, anime, title, number,args):
    anime = clean_name(anime)
    os.makedirs(f"{path}/{anime}", exist_ok=True)
    logging.info(f"Downloading E{number} {title}")
    if os.path.exists(f"{path}/{anime}/{anime} E{number} {title}.mp4"):
        logging.info(f"File already exists: {path}/{anime}/{anime} E{number} {title}.mp4")
        logging.warning("Existing output was not checked against the source; refusing to treat it as complete")
        return False

    downloader = args.downloader
    if 'vidtub' in url or 'mt.nekostream.site' in url or 'norami.top' in url:
        downloader = 'native'
        logging.info(f"Switching downloader to Native Download for E{number} {title}")
        url = filer_segments(url, referer, title, number,args)

    
    if downloader == 'yt-dlp':
        ydl_opts = {
            # 'format': 'bv+ba',  
            'http_headers':  {
                    'user-agent': "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
                    'accept': "*/*",
                    'origin': referer,
                    'referer': referer,
                    
                    'priority': "u=1, i"
                },

            'generic':{
                'impersonate': 'Edge',
            },
            # 'cookiesfrombrowser': ('chrome'),
            # 'verbose':True,
            # 'debug_printtraffic':True,
            'socket_timeout':10,
            'nocheckcertificate': True,
            # 'encoding':'gzip, deflate, br, zstd',
            'fixup': 'detect_or_warn',
            
        }
        if args.debug:
            ydl_opts['debug_printtraffic'] = True
            ydl_opts['verbose'] = True

        

        if args.quality:
            # ydl_opts['format'] = f'bv[height<=?{args.quality}]+ba'
            ydl_opts['format_sort'] = [f'res:{args.quality}']
        if args.debug:
            logging.debug(ydl_opts)
        return download_hls(
            url, ydl_opts, f"{path}/{anime}/{anime} E{number} {title}.mp4",
            connections=args.connections, adaptive=args.adaptive_concurrency,
        )

    elif downloader == 'ffmpeg':
        headers = (
            "user-agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/141.0.0.0 Safari/537.36\r\n"
            f"referer: {referer}\r\n"
            f'accept-language:en-US,en;q=0.9\r\n'
            'accept-encoding: gzip, deflate, br, zstd\r\n'
            "accept: */*\r\n"
   
            "sec-fetch-dest: empty\r\n"
            "sec-fetch-mode: cors\r\n"
            "sec-fetch-site: cross-site\r\n"
        )
        # print(headers)
        cmd = [
            "ffmpeg",
            '-extension_picky', '0',
            "-headers", headers,
            "-i", url,
            # "-acodec", "copy",
            # '-vcodec', 'copy',
            '-c', 'copy',
            "-loglevel", "debug",
            "-y",
            f"{path}/{anime}/{anime} E{number} {title}.mp4"
        ]

        if args.debug:
            print(cmd)
        subprocess.run(cmd, check=True)
        return True

    elif downloader == 'N_m3u8DL-RE':
        command = [
            'N_m3u8DL-RE',url,
            "-H","user-agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/141.0.0.0 Safari/537.36",
            "-H",f"referer: {referer}",
            "-H",f'accept-language:en-US,en;q=0.9',
            "-H",'accept-encoding: gzip, deflate, br, zstd',
            "-H","accept: */*",

            "-H","sec-fetch-dest: empty",
            "-H","sec-fetch-mode: cors",
            "-H","sec-fetch-site: cross-site",
            '--save-dir',f"{path}/{anime}",
            '--log-level', 'DEBUG',
            '--save-name', f"{anime} E{number} {title} ",
            '-M', 'format=mp4'
    ]
        if args.debug:
            print(command)
        subprocess.run(command, check=True)
        return True

    elif downloader == 'native':

        PNG_SIG = b"\x89PNG\r\n\x1a\n" # bytes injected by the server to prevent direct downloads, we need to remove it before saving the file
   
        resp = another_request.get(url,headers={
            'user-agent': "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
        })
        media = m3u8.loads(resp.text)
       

        with open(f"{path}/{anime}/{anime} E{number} {title}.mp4", 'wb') as f:
            for index, segment in enumerate(media.segments, 1):
                try:
                    seg_resp = another_request.get(segment.absolute_uri, timeout=15, headers={
                        "referer": referer,
                        'user-agent': "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
                    })
                    seg_resp.raise_for_status()
                    data = seg_resp.content

                    # Remove fake PNG header if present
                    if data.startswith(PNG_SIG):
                        i = data.find(b"IEND")
                        if i != -1:
                            if args.debug:
                                logging.info(f"Removing fake PNG header from segment {index}")
                            data = data[i + 8:]  # Skip 'IEND' (4 bytes) + CRC (4 bytes)

                    f.write(data)
                    
                    if index % 10 == 0:
                        print(f"Progress: {index}/{len(media.segments)} segments...", end="\r")
                        
                except another_request.exceptions.RequestException as e:
                    print(f"Error downloading segment {index}: {e}")
                    return False
        return True
         

        
def subtitles(response, session, args, anime, number, title):
    anime = clean_name(anime)
    if isinstance(response, dict) and isinstance(response.get('tracks'), list):
        for track in response['tracks']:
            try:
                if not isinstance(track, dict):
                    continue
                logging.info(f"Track Found: {track.get('label')} ({track.get('kind')})")
                label = track.get('label')
                kind = track.get('kind')
                if (not isinstance(label, str) or not label.strip()
                        or not isinstance(track.get('file'), str) or not track['file']
                        or kind not in ('captions', 'subtitles')
                        or args.subtitle_lang.lower() not in label.lower()):
                    continue
                logging.info(f"Track: {label} ({kind})")
                language_name = label.split()[0]
                code = Language.find(language_name).language
                output = f"{args.path}/{anime}/{anime} E{number} {title}.{code}.vtt"
                if not os.path.exists(output):
                    logging.info(f"Downloading subtitles for E{number} {title} {label}")
                    s_r = session.get(track['file'], headers={"referer": "https://megaplay.buzz/"})
                    if s_r.status_code == 200:
                        os.makedirs(f"{args.path}/{anime}/", exist_ok=True)
                        with open(output, 'wb') as f:
                            f.write(s_r.content)
            except Exception as exc:
                logging.warning("Could not save subtitle track: %s", type(exc).__name__)
                    
            # else:
            #     logging.warning(f"Track Request Error{s_r.text}")

def main():
    services_availble = ['megaplay', 'vidstream', 'kiwi', 'vidcloud', 'vidplay', 'hd']
    
    def source_type(value):    
        sources = value.split(",") if ',' in value else [value]
        invalid = set(sources) - set(services_availble)
        if invalid:
            raise argparse.ArgumentTypeError(
                f"Invalid source(s): {', '.join(invalid)}"
            )
        return sources
    
    def episode_type(value):
        if ',' in value:
            episode_ = value.split(",")
        else:
            episode_ = [value]
        return episode_
    
    try:
        version = package_version("anikoto")
    except PackageNotFoundError:
        version = "uninstalled source checkout"
    session = requests.Session()
    # session.verify = False
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
        "x-requested-with": "XMLHttpRequest",
    })
    parser = argparse.ArgumentParser(description="Anikoto (https://anikoto.tv/) Downloader", epilog="Example usage:\n python3 anikoto.py OPTIONS URL")
    parser.add_argument("--version","-v", action="version", version=f"%(prog)s {version}")
    parser.add_argument("--debug", action="store_true", help="Enable debug mode")
    parser.add_argument("url", help="Video Url like: https://anikoto.tv/watch/solo-leveling-ilh08/ep-1")
    parser.add_argument("--quality","-q", choices=['2160','1440',"1080", "720", "480",'360'],default="1080", help="Choose a Quality")
    parser.add_argument("--audio", "-a", choices=['sub', 'dub'], default='dub', help="Download Audio")
    parser.add_argument("--downloader", "-d", choices=['yt-dlp', 'N_m3u8DL-RE', 'ffmpeg'], default='yt-dlp', help="Downloader")
    parser.add_argument("--connections", type=int, default=4, help="Maximum HLS fragment connections (default: 4)")
    parser.add_argument("--no-adaptive-concurrency", dest="adaptive_concurrency", action="store_false",
                        help="Do not retry failed HLS downloads with fewer connections")
    parser.add_argument("--subtitles", "-ss", action="store_true",default=True, help="Download Subs")
    parser.add_argument("--list", action="store_true",default=False, help="List Episodes")
    parser.add_argument("--last", action="store_true",default=False, help="Only Download Last Episode")
    parser.add_argument("--subtitle-lang", "-sl",metavar="LANG",default="English",help="Subtitle language to download (matches track label, e.g. English, Spanish, Arabic)")
    parser.add_argument("--path", "-p", help="path to save the file", default=os.getcwd())
    parser.add_argument("--source", '-s', help=f"Comma-separated list of sources to download from {[s for s in services_availble]}",  type=source_type, default=services_availble)
    parser.add_argument("--episode", '-e', help=f"Comma-separated list of Episodes to download",  type=episode_type,)
    
    parser.add_argument("--range", "-r", help="Specify episode range (e.g. 1-5) if you want to download only episode 1129 use 1129-1129")


    args = parser.parse_args()
    if args.connections < 1:
        parser.error("--connections must be at least 1")
    if args.debug:
        logging.info("Selected Args"+str(args))
    r = session.get(args.url)

    parsed = urlparse(r.url)
    domain = f"{parsed.scheme}://{parsed.netloc}"
    if not args.source:
        args.source = services_availble

    search = re.search(rf'{domain}/anime/getinfo/(\d+)', r.text)
    soup = BeautifulSoup(r.text, 'html.parser')
    title_element = soup.find('h1', class_='title d-title')
    anime = title_element.get_text(strip=True)
    if not search:
        logging.error("Error: Unable to find the video ID in the provided URL.")
        exit(1)
    video_id = search.group(1)
    r = session.get(f"{domain}/ajax/episode/list/{video_id}?vrf=")
    html_code = r.json()['result']


    soup = BeautifulSoup(html_code, 'html.parser')
    episodes = soup.find_all('li', {'data-html': 'true'})
    episode_data = []

    i = 1
    for episode in episodes:
        title = episode.get('title')
        data_ids = episode.find('a').get('data-ids')
        data_mal = episode.find('a').get('data-mal')
        data_timestamp = episode.find('a').get('data-timestamp')
        print(f"Scrapping {i}  ", end="\r")
        episode_data.append({'title': title, 'data-ids': data_ids, 'data-mel': data_mal, 'data-timestamp': data_timestamp, 'number': i})
        i+=1
    del i

    for number, data in enumerate(episode_data, start=1):
        print(f"{number}: {data['title']}")
        if args.debug:
            title = data['title']
            print(f"Data IDs: {data['data-ids']}")
            data_ids = data['data-ids']
            data_mel = data['data-mel']
            print(f"Data MAL: {data_mal}")
            data_timestamp = data['data-timestamp']
            print(f"Data Timestamp: {data['data-timestamp']}")
            print()


    if args.range:
        try:
            start, end = map(int, args.range.split('-'))
            episode_data = episode_data[start-1:end]
            logging.info(f"Downloading episodes {start} to {end}:")
            for number, data in enumerate(episode_data, start=start):
                print(f"{number}: {data['title']}")
        except Exception as e:
            logging.info(f"Invalid range format. Use like '1-5'. Error: {e}")
            exit(1)
    
    if args.episode:
        episode_data = [episode_data[int(number)-1] for number in args.episode]
        logging.info(f"Downloading episodes :")
        for number, data in enumerate(episode_data):
            print(f"{number}: {data['title']}")
             
      

    if args.list:
        logging.info("List of Episodes:")
        for data in episode_data:
            print(f"{data['number']}: {data['title']}")
        exit(0)

    if args.last:
        episode_data = episode_data[-1:]
        logging.info("Last Episode:")
        # if args.debug:
        for data in episode_data:       
            print(f"{data['number']}: {data['title']}")


    completed_episodes = set()
    for data in episode_data: 
        try:
            number = data['number']
            title = data['title']
            url = f"{domain}/ajax/server/list"
            querystring = {"servers":data['data-ids']}

            r = session.get(url, params=querystring)
            print(f"Scrapping E{number} {title}  ", end="\r")
            soup = BeautifulSoup(r.json()['result'], 'html.parser')
          
       
            servers = soup.find_all('div', class_='type')

            server_data = []
            for server in servers:
    
                server_type = server.get('data-type').upper() 
                server_item = server.find_all('li') 
                for li in server_item:
                    data_link_id = li.get('data-link-id')
                    server_data.append({'type': server_type, 'data-link-id': data_link_id, 'li': li.text})

            
            for data in server_data:
                if args.debug:
                    print()
                    print(f"type: {data['type']}")
                    print(f"data-link-id: {data['data-link-id']}")
                    print(f"server_item: {data['li']}")
                    print()

                if args.audio:
                    if data['type'].lower() != args.audio.lower():
                        if args.debug:
                            print(f"Skipping {data['type']} for E{number} {title} as it does not match the requested audio type {args.audio}")
                        continue
                if args.source:
                    source = data['li'].lower()
                    if '-' in source:
                        source = source.split('-')[0].strip()
                    if source not in args.source:
                        if args.debug:
                            print(f"Skipping {data['li']} for E{number} {title} as it is not in the requested sources {args.source}")
                        continue

                url = f"{domain}/ajax/server"
                
                querystring = {"get":data['data-link-id']}
                try:
                    r = session.get(url, params=querystring)
                except Exception as e:
                    if args.debug:
                        print(format_exc())
                    continue

                url = r.json()['result']['url']
     
                main_r = session.get(url, headers={
                    "referer": f"{domain}/",
                })

                try:
                    soup = BeautifulSoup(main_r.text, "html.parser")
                    player = soup.select_one("#megaplay-player[data-id]")
                    script = next(
                        (s["src"] for s in soup.select("script[src]") if "e1-player" in s["src"]),
                        None,
                    )
                    if player is None or script is None:
                        raise ExtractionError("Unsupported embed layout: MegaPlay player/script missing.")
                    js = session.get(script).text
                    key, iv, secret, ttl = player_parameters(js)
                except:
                    if args.debug:
                        print(format_exc())

                if 'hd' in args.source or 'vidstream' in args.source:
                    id_ = re.search(r' data-id=\"(\d+)\"', main_r.text)
                    if id_:
                        id_ = id_.group(1)

                        r = session.get("https://megaplay.buzz/stream/getSourcesNew", params={"id":id_, 'id':id_})
                        if args.debug:
                            print(r.text, file=sys.stderr)

                        if r.headers.get('Content-Type') == 'application/json':
                            if isinstance(r.json(), dict):  
                                if 'enc' not in r.json():
                                    try:
                                        m3u8_url = r.json()['sources']['file']
                                    except KeyError:
                                        logging.error(f"Error: 'sources' or 'file' key not found in JSON response for E{number} {title}. Response: {r.json()}")
                                        continue
                                else:
                                    script = next(
                                            (s["src"] for s in soup.select("script[src]") if "e1-player" in s["src"]),
                                            None,
                                        )
                                    key, iv, secret, ttl = player_parameters(js)
                                    m3u8_url = decrypt_source(r.json()["enc"], key, iv) 
                                    if isinstance(m3u8_url, list):
                                        m3u8_url = next((s for s in m3u8_url if isinstance(s, dict) and s.get("file")), None)
                                    if isinstance(m3u8_url, dict):
                                        m3u8_url = m3u8_url.get("file")
                                    m3u8_url = signed_url(m3u8_url, secret, ttl)
                                if args.debug:
                                    print(m3u8_url)

                                subtitles(r.json(), session, args, anime, number, title)
                            
                                if data['type'].lower() == args.audio.lower():
                                    if download(m3u8_url, "https://megaplay.buzz/", args.path, anime, title, number, args):
                                        completed_episodes.add(number)
                                else:
                                    if args.debug:
                                        print(f"Skipping download for E{number} {title} as the audio type {data['type']} does not match the requested audio type {args.audio}")
   
                if 'vidplay' in args.source:
                    if not os.path.exists(f"{args.path}/{anime}/{anime} E{number} {title}.mp4"):
                        data_id = re.search(r'data-id="(\d+)"', main_r.text)
                        if data_id:
                            data_id = data_id.group(1)
                        sub_type = re.search(r"type:\s*'([^']+)'", main_r.text)
                        if sub_type:
                            sub_type = sub_type.group(1)
                    
                        if data_id and sub_type:
                            if args.debug:
                                print(f"data_id: {data_id}")
                                print(f"sub_type: {sub_type}")
                            url = f'https://vidtube.site/stream/getSourcesNew?id={data_id}&type={sub_type}&id={data_id}&type={sub_type}'
                            domain2 = 'https://vidtube.site'
                            res = session.get(url, headers={
                                "referer": f"{domain2}/",
                            })
                            if res.status_code == 200:
                                if args.debug:
                                    print(res.json())
                                subtitles(res.json(), session, args, anime, number, title)
                                # looks like they have garbage in the m3u8
                                
                                manifest = res.json()['sources']['file']

                                if sub_type.lower() == args.audio.lower():
                                    if download(manifest, "https://vidtube.site/", args.path, anime, title, number, args):
                                        completed_episodes.add(number)
                                else:
                                    if args.debug:
                                        print(f"Skipping download for E{number} {title} as the audio type {sub_type} does not match the requested audio type {args.audio}")

    
                        id_2 = re.search(r' data-ep-id=\"(\d+)\"', main_r.text)

                        if id_2:
                            id_2 = id_2.group(1)
                            type_ = re.search(r"type: '(\w+)',", main_r.text)
                            if not type_:
                                raise Exception("Error: type not found")
                            type_ = type_.group(1)
                            domain2 = re.search(r"domain2_url: '(.+)',", main_r.text)
                            if not domain2:
                                raise Exception("Error: domain not found")
                            domain2 = domain2.group(1)
                            
                            response = session.get(f'{domain2}/save_data.php?id={id_2}-{type_}', headers={
                                'referer': domain
                            })

                            subtitles(response.json()['data'], session, args, anime, number, title)

                            if type_.lower() == args.audio.lower():
                                    if download(response.json()['data']['sources'][0]['url'], domain, args.path, anime, title, number, args):
                                        completed_episodes.add(number)
                            else:
                                if args.debug:
                                    print(f"Skipping download for E{number} {title} as the audio type {type_} does not match the requested audio type {args.audio}")
                
        except Exception as e:
            logging.error(f'ERROR:{e}')
            if args.debug:
                print(format_exc())


    if 'kiwi' in args.source:
        try:
            if 'kiwi' in args.source:
                for data in episode_data:
                    number = data['number']
                    # print(f'https://mapper.kotostream.online/api/mal/{data['data-mel']}/{number}/{data['data-timestamp']}')
                    # r = session.get(f"https://mapper.kotostream.online/api/mal/{data['data-mel']}/{number}/{data['data-timestamp']}", timeout=5, verify=False) # seems down 
                    logging.info(f"Trying to get stream URL for E{number} {data['title']} from Kiwi Stream")
                    logging.info(f"Request URL: https://mapper.nekostream.site/api/mal/{data['data-mel']}/{number}/{data['data-timestamp']}")
                    r = session.get(f"https://mapper.nekostream.site/api/mal/{data['data-mel']}/{number}/{data['data-timestamp']}", headers={
                        'User-Agent': "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36 Edg/146.0.0.0",
                        'referer': domain,
                        'origin': domain,   

                    })
                    if r.status_code == 200:
                        for stream in r.json():
                            if "Stream" in stream and args.quality in stream:
                                # print(stream)
                                if args.debug:
                                    print(r.json())
                                server_code = r.json()[stream][args.audio]['url']
                                url = f"{domain}/ajax/server"
                                querystring = {"get":server_code}
                                r = session.get(url, params=querystring)
                                url = r.json()['result']['url']
                                if "#" in url:
                                    url = base64.b64decode(url.split("#")[1]).decode('utf-8')
                                    # download(url, f"{domain}/", args.path,anime, data['title'], number, args,)
                                    if download(url, f"https://kwik.cx2.mewcdn.online", args.path, anime, data['title'], number, args):
                                        completed_episodes.add(number)
                

                    
        except Exception as e:
            logging.error(f'ERROR:{e}')
            if args.debug:
                print(format_exc())

    if not episode_data or any(data['number'] not in completed_episodes for data in episode_data):
        logging.error("One or more requested episodes did not complete")
        return 1
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        logging.error(f"An error occurred: {e}")
        logging.debug(format_exc())
        sys.exit(1)
