""" timer.py
    Handles the server that operates the timer and API calls.

Author: Jesse Phillips <jesse@jessephillips.uk>
Version 1.0.0
"""

import os
import json
import base64
import urllib
import http.server
import socketserver
import threading
import time
from displayDiagnostics import LOG, ROUTES, RequestTracker, configure
from typing import Tuple
from http import HTTPStatus
from stateManager import StateFile
from displaySettings import read_settings, save_settings


def getSetup(setupFile: str) -> dict:
    """ Gets the setup data from LEDSetup.json.
    Args:
        setupFile (str): the filepath to the setup file.
    Returns:
        dict: the setup data.
    """
    with open(setupFile, 'r', encoding="UTF-8") as fp:
        setup = json.load(fp)
    return setup


class HTTPServerHandler(http.server.SimpleHTTPRequestHandler):
    state = StateFile()
    # All requests share these locks, including the complete read/update/write.
    message_lock = threading.Lock()
    settings_lock = threading.Lock()

    def diagnostic(self, event, elapsed=0):
        path = getattr(self, "path", "").partition("?")[0]
        route = path if path in ROUTES else ("other" if path else "awaiting-headers")
        LOG.warning("%s client=%s route=%s elapsed_s=%.2f", event,
                    self.client_address[0], route, elapsed)

    def handle_one_request(self):
        tracker = self.server.tracker
        tracker.begin(self)
        try:
            super().handle_one_request()
        except Exception as exc:
            self.diagnostic("request-error:" + type(exc).__name__)
            self.close_connection = True
        finally:
            tracker.finish(self)

    def log_request(self, code="-", size="-"):
        if isinstance(code, int) and code >= 400:
            self.diagnostic("http-" + str(int(code)))

    def log_message(self, fmt, *args):
        # The base handler reports socket timeouts here. Never format raw input.
        if any(isinstance(arg, TimeoutError) for arg in args):
            self.diagnostic("socket-timeout")

    def __init__(self,
                 request: bytes,
                 client_address: Tuple[str, int],
                 server: socketserver.BaseServer):
        super().__init__(request, client_address, server)

    def generateResponse(self, file: str) -> bytes:
        """ Generates an HTTP response.
        Args:
            file (str): the file the user is asking for.
        Returns:
            bytes: the file data, encoded as a stream of bytes.
        """
        if file.endswith(".json"):
            with open(file, 'r', encoding="UTF-8") as fp:
                jSON = json.load(fp)
            return json.dumps(jSON).encode()
        elif (file.endswith(".js") or
              file.endswith(".html") or
              file.endswith(".css")):
            with open(file, 'r', encoding="UTF-8") as fp:
                return fp.read().encode()
        elif (file.endswith(".gif") or file.endswith(".jpg")
              or file.endswith(".jpeg") or file.endswith(".png")
              or file.endswith(".tiff")):
            with open(file, 'rb') as fp:
                return fp.read()
                #return base64.b64encode(fp.read())
        return None

    def generateAPIResponseHeaders(self, name: str) -> None:
        """ Generates headers for responding to API requests.
            Sets them using self.send_header - no need to return anything.
        """
        match name:
            case "/message-state" | "/pending" | "/clear-pending" | "/consume" \
                 | "/clear-active" | "/get-image-list":
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header("Content-Type",
                                 "application/json; charset=utf-8")

    def generateAPIResponse(self, name: str, data: str = None) -> bytes:
        """ Generates an API response.
        """
        if name == "/get-image-list":
            return self.state.getImageList()

        with self.message_lock:
            match name:
                case "/message-state":
                    return self.state.readState()
                case "/pending":
                    return self.state.handlePending(data)
                case "/clear-pending":
                    return self.state.clearPending()
                case "/consume":
                    return self.state.consume()
                case "/clear-active":
                    return self.state.clearActive()

    def birthdayState(self):
        # Only held in memory, server restart clears the greeting.
        with self.server.birthday_lock:
            remaining = int((self.server.birthday_until - time.monotonic()) * 1000)
            if remaining > 0:
                return {
                    "name": self.server.birthday_name,
                    "image": self.server.birthday_image,
                    "remainingMs": remaining,
                }
        return None

    def handleBirthday(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 512:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            name = data.get("name") if isinstance(data, dict) else None
            if not isinstance(name, str):
                raise ValueError
            image = data.get("image", False)
            if type(image) is not bool:
                raise ValueError                        
            duration = data.get("duration", 15)
            if type(duration) is not int or duration not in (15, 30, 60, 120):
                raise ValueError
            name = " ".join(name.split())
            if len(name) > 32 or not name.isprintable() and name:
                raise ValueError
        except (ValueError, UnicodeError):
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        with self.server.birthday_lock:
            self.server.birthday_name = name
            self.server.birthday_image = image
            self.server.birthday_until = time.monotonic() + duration if (name or image) else 0
        response = b'{"ok":true}'
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def handleInternalServerError(self) -> None:
        """ Handles server-side errors.
            Any error encountered here is assumed to be a 500 error.
        """
        self.send_response(500)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(bytes("500: Internal Server Error.".encode()))

    def serveBirthdayImage(self):
        path = os.path.join(os.path.dirname(__file__), "birthday-image.bin")
        try:
            with self.server.birthday_lock:
                with open(path, "rb") as file:
                    image = file.read()
        except FileNotFoundError:
            self.send_error(404, "No birthday image has been saved.")
            return
        except OSError:
            self.send_error(500, "Could not read the saved image.")
            return

        if image.startswith(b"\x89PNG\r\n\x1a\n"):
            kind = "image/png"
        elif image.startswith(b"\xff\xd8\xff"):
            kind = "image/jpeg"
        else:
            self.send_error(415, "The saved image is not a JPEG or PNG.")
            return

        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(image)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(image)

    def saveBirthdayImage(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = 0
        if not 1 <= size <= 5 * 1024 * 1024:
            self.send_error(400, "Choose an image up to 5 MiB.")
            return

        kind = self.headers.get_content_type()
        signatures = {
            "image/jpeg": b"\xff\xd8\xff",
            "image/png": b"\x89PNG\r\n\x1a\n",
        }
        if kind not in signatures:
            self.send_error(415, "Choose a JPEG or PNG.")
            return

        image = self.rfile.read(size)
        if len(image) != size or not image.startswith(signatures[kind]):
            self.send_error(400, "Image data does not match its format.")
            return

        path = os.path.join(os.path.dirname(__file__), "birthday-image.bin")
        temporary = path + ".tmp"
        try:
            with self.server.birthday_lock:
                with open(temporary, "wb") as file:
                    file.write(image)
                os.replace(temporary, path)
        except OSError:
            self.send_error(500, "Could not save the image.")
            return

        self.send_response(204)
        self.end_headers()

    def do_POST(self) -> None:
        """ Handles all POST requests.
            Some sections of Philip's API implementation POST, others
            prefer to GET.  Thanks, Philip - I hate this.
        """

        if self.path == "/api/birthday-image":
            self.saveBirthdayImage()
            return

        if self.path == "/api/birthday":
            self.handleBirthday()
            return

        if self.path == "/api/display-settings":
            try:
                content_length = int(self.headers.get("Content-Length", "0"))

                if not 0 < content_length <= 1024:
                    raise ValueError("Invalid settings request size.")

                data = json.loads(
                    self.rfile.read(content_length).decode("utf-8")
                )

                if not isinstance(data, dict):
                    raise ValueError("Settings must be a JSON object.")

                style = data.get("twoDetailStyle")

                if style not in ("ABCD", "ABCDEF"):
                    raise ValueError("twoDetailStyle must be ABCD or ABCDEF.")

            except (ValueError, UnicodeDecodeError):
                self.send_error(
                    HTTPStatus.BAD_REQUEST,
                    "Expected twoDetailStyle to be ABCD or ABCDEF."
                )
                return

            try:
                with self.settings_lock:
                    settings = save_settings(style)
                response = json.dumps(settings).encode("utf-8")
            except (OSError, ValueError):
                self.handleInternalServerError()
                return

            self.send_response(HTTPStatus.OK)
            self.send_header(
                "Content-Type",
                "application/json; charset=utf-8"
            )
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)
            return
        
        if self.path.startswith("/api/message-state/"):
            if self.path.endswith("/pending"):
                self.send_response(HTTPStatus.OK)
                self.generateAPIResponseHeaders("/pending")
                self.end_headers()
                data = self.rfile.read(int(self.headers['Content-Length']))
                self.wfile.write(bytes(self.generateAPIResponse("/pending",
                                                                data),
                                       encoding='utf8'))
            elif self.path.endswith("/clear-pending"):
                self.send_response(HTTPStatus.OK)
                self.generateAPIResponseHeaders("/clear-pending")
                self.end_headers()
                self.wfile.write(
                    bytes(self.generateAPIResponse("/clear-pending"),
                          encoding='utf8'))
            elif self.path.endswith("/consume"):
                self.send_response(HTTPStatus.OK)
                self.generateAPIResponseHeaders("/consume")
                self.end_headers()
                self.wfile.write(bytes(self.generateAPIResponse("/consume"),
                                       encoding='utf8'))
            elif self.path.endswith("/clear-active"):
                self.send_response(HTTPStatus.OK)
                self.generateAPIResponseHeaders("/clear-active")
                self.end_headers()
                self.wfile.write(
                    bytes(self.generateAPIResponse("/clear-active"),
                          encoding='utf8'))
            else:
                self.handleInternalServerError()
        else:
            self.handleInternalServerError()

    def do_GET(self) -> None:
        """ Handles all GET requests.
        """
        self.path = self.path.split('?')[0]

        if self.path == "/api/birthday-image":
            self.serveBirthdayImage()
            return
        
        if self.path == "/api/display-settings":
            try:
                with self.settings_lock:
                    settings = read_settings()
                response = json.dumps(settings).encode("utf-8")
            except (OSError, ValueError):
                self.handleInternalServerError()
                return

            self.send_response(HTTPStatus.OK)
            self.send_header(
                "Content-Type",
                "application/json; charset=utf-8"
            )
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)
            return

        if self.path == "/api/message-state":
            self.send_response(HTTPStatus.OK)
            self.generateAPIResponseHeaders("/message-state")
            self.end_headers()
            state = json.loads(self.generateAPIResponse("/message-state"))
            state["birthday"] = self.birthdayState()
            self.wfile.write(json.dumps(state).encode("utf-8"))
        elif self.path == "/api/get-image-list":
            self.send_response(HTTPStatus.OK)
            self.generateAPIResponseHeaders("/get-image-list")
            self.end_headers()
            self.wfile.write(bytes(self.generateAPIResponse("/get-image-list"),
                                   encoding='utf8'))
        elif self.path.startswith('/'):
            self.path = urllib.parse.unquote(self.path)
            requestedFile = f"src{os.sep}http{self.path.replace('/', os.sep)}"
            if not os.path.exists(requestedFile):
                self.send_response(404)
                self.send_header("Content-Type",
                                 "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(bytes("404: File Not Found.".encode()))
                return
            self.send_response(HTTPStatus.OK)
            if self.path.endswith(".json"):
                self.send_header("Content-Type",
                                 "application/json; charset=utf-8")
            elif self.path.endswith(".js"):
                self.send_header("Content-Type",
                                 "application/javascript; charset=utf-8")
            elif self.path.endswith(".html"):
                self.send_header("Content-Type",
                                 "text/html; charset=utf-8")
            elif self.path.endswith(".css"):
                self.send_header("Content-Type",
                                 "text/css; charset=utf-8")
            elif self.path.endswith(".gif"):
                self.send_header("Content-Type",
                                 "image/gif")
            elif self.path.endswith(".png"):
                self.send_header("Content-Type",
                                 "image/png")
            elif self.path.endswith(".tiff"):
                self.send_header("Content-Type",
                                 "image/tiff")
            elif self.path.endswith(".jpg") or self.path.endswith(".jpeg"):
                self.send_header("Content-Type",
                                 "image/jpeg")
            else:
                self.handleInternalServerError()
                return
            self.end_headers()
            self.wfile.write(bytes(self.generateResponse(requestedFile)))
        else:
            self.handleInternalServerError()
            return

class DisplayHTTPServer(socketserver.ThreadingTCPServer):
    """Allow several clients while limiting stalled connections."""

    daemon_threads = True
    request_queue_size = 32

    def __init__(self, server_address, handler):
        self.tracker = RequestTracker()
        self.birthday_lock = threading.Lock()
        self.birthday_name = ""
        self.birthday_image = False
        self.birthday_until = 0
        self._connection_slots = threading.BoundedSemaphore(32)
        super().__init__(server_address, handler)

    def service_actions(self):
        self.tracker.tick()

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(5)
        return request, address

    def process_request(self, request, client_address):
        if not self._connection_slots.acquire(blocking=False):
            self.tracker.reject()
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_slots.release()


def runServer() -> None:
    """ Runs the internal server for the LED Displays and messaging API.
    """
    configure()
    LOG.info("starting")
    try:
        setup = getSetup(f"src{os.sep}LEDSetup.json")
        address = setup.get("bind_address", setup["hostname"])
        with DisplayHTTPServer((address, setup["port"]), HTTPServerHandler) as server:
            LOG.info("listening port=%d", server.server_address[1])
            server.serve_forever()
    except Exception as exc:
        LOG.error("server-error type=%s errno=%s", type(exc).__name__, getattr(exc, "errno", None))
        raise
    finally:
        LOG.info("server loop exited")
