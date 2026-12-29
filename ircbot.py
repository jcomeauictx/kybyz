#!/usr/bin/python3
'''
IRC communications for server discovery
'''
# pylint: disable=multiple-imports
# the following is for newer, pip-installed pylint
# pylint: disable=bad-option-value, consider-using-f-string
import sys, os, socket, pwd, threading, time
from kbcommon import CACHED, logging, TO_PAGE, CHANNEL, JSON, POSTS_QUEUE
from kbutils import decrypt, check_username

IRCSERVER = 'irc.lfnet.org'
PORT = 6667
BUFFERSIZE = 16 * 1024  # make it big enough to get full banner from IRC server
CRLF = '\r\n'
TIMEOUT = int(os.getenv('KB_DELAY') or 600)
MAXSIZE = 1024 * 1024
MAXCACHE = MAXSIZE * 1024
MAXTRIES = 10  # consecutive failed connections before monitor gives up

class IRCBot():
    '''
    Implements IRC client

    see https://www.techbeamers.com/create-python-irc-bot/
    also https://datatracker.ietf.org/doc/html/rfc2812
    '''
    # pylint: disable=too-many-instance-attributes
    retry_delay = 3  # seconds; multiplied by number of consecutive tries
    def __init__(self, server=IRCSERVER, port=PORT,
                 nickname=None, realname=None):
        '''
        initialize the client

        a server that can't be reached yet doesn't stop the bot from
        starting; monitor() keeps trying to connect

        >>> unused = socket.socket()
        >>> unused.bind(('127.0.0.1', 0))  # bound, not listening: refused
        >>> bot = IRCBot('127.0.0.1', unused.getsockname()[1], 'kb', 'kb')
        >>> bot.terminate = True
        >>> unused.close()
        '''
        self.client = self.stream = None  # set by connect()
        self.server = server
        self.port = port
        self.nickname = nickname or pwd.getpwuid(os.geteuid()).pw_name
        # NOTE: when we implement true p2p networking, realname should include
        # connection port (or maybe not, now that we're using KB_COMMS)
        # GECOS is often empty, and servers such as InspIRCd reject a USER
        # command with an empty realname (461 Not enough parameters)
        self.realname = (realname or pwd.getpwuid(os.geteuid()).pw_gecos
                         or self.nickname)
        # if the server can't be reached yet (no network at startup, or
        # the server is down), don't raise: monitor() finds the socket
        # unconnected and keeps trying, the same as after a lost connection
        try:
            self.connect(server, port, self.nickname, self.realname)
        except OSError as problem:
            logging.warning('could not connect to %s:%s: %s',
                            server, port, problem)
        self.terminate = False
        daemon = threading.Thread(target=self.monitor, name='ircbot_daemon')
        daemon.daemon = True
        daemon.start()

    def nick(self, nickname):
        '''
        set new nickname
        '''
        self.client.send(('NICK %s\r\n' % nickname).encode())

    def join(self, channel=CHANNEL):
        '''
        join a new channel
        '''
        self.client.send(('JOIN %s\r\n' % channel).encode())

    def leave(self, channel=CHANNEL):
        '''
        join a new channel
        '''
        self.client.send(('PART %s\r\n' % channel).encode())

    def user(self, nickname, realname):
        '''
        tell server the names (the tuple (nickname, realname)) to use
        '''
        names = (nickname, realname)
        self.client.send(('USER %s 0 * :%s\r\n' % names).encode())

    def connect(self, server, port, nickname, realname):
        '''
        connect to the server and identify ourselves

        the channel is joined by monitor() once the server welcomes us:
        servers such as InspIRCd answer a JOIN sent before then with
        451 (You have not registered), and the bot never gets in
        '''
        self.client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # enable keepalives at the socket (SOL_SOCKET) level
        self.client.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # after 1 second of TCP inactivity, trigger keepalive pings
        self.client.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 1)
        # send a keepalive ping every 60 seconds
        self.client.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 60)
        # quit after 5 consecutive failures
        self.client.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 5)
        self.stream = self.client.makefile()
        self.client.connect((server, port))
        self.user(nickname, realname)
        self.nick(nickname)

    def readline(self):
        '''
        return next line from the server, or '' if the connection is lost
        '''
        try:
            return self.stream.readline()
        except OSError as problem:  # e.g. reset, or keepalive timeout
            logging.warning('error reading from IRC server: %s', problem)
            return ''

    def reconnect(self, tries=1):
        '''
        replace the current connection with a new one

        waits longer before each consecutive try, to avoid hammering the
        server. a failure to connect is only logged: the next read from
        the unconnected socket fails, and monitor() will try again
        '''
        logging.warning('lost IRC connection, reconnecting (try %d)', tries)
        time.sleep(self.retry_delay * tries)
        stale = (self.stream, self.client)
        try:
            self.connect(self.server, self.port, self.nickname, self.realname)
        except OSError as problem:
            logging.warning('could not reconnect to %s:%s: %s',
                            self.server, self.port, problem)
        finally:
            for closable in stale:
                try:
                    closable.close()
                except (AttributeError, OSError):
                    pass

    def privmsg(self, target, message):
        '''
        simulates typing a message in ircII with no preceding command

        target should be a channel name preceded by '#', or nick

        message should not have any embedded CRLFs, or non-ASCII characters.

        >>> sent = []
        >>> bot = IRCBot.__new__(IRCBot)
        >>> bot.sendchunk = sent.append
        >>> bot.privmsg('#kybyz', 'two words ' * 60)  # too long for one line
        >>> len(sent) > 1
        True
        >>> all(line.startswith(b'PRIVMSG #kybyz :') for line in sent)
        True
        '''
        sep = '\xa0'  # separates prefix from message
        logging.debug('message: %r', message)
        testmsg = ' '.join([CACHED['irc_id'], 'PRIVMSG', target, sep + message])
        logging.debug('testmsg: %s', testmsg.replace(sep, ':'))
        if len(testmsg) <= 510:
            self.sendchunk(('PRIVMSG %s :%s\r\n' % (target, message)).encode())
        else:
            pieces = testmsg[:510].split(sep)
            chunklength = len(pieces[-1])
            for chunk in [message[i:i+chunklength]
                          for i in range(0, len(message), chunklength)]:
                logging.debug('sending chunk %s', chunk)
                self.sendchunk(
                    ('PRIVMSG %s :%s\r\n' % (target, chunk)).encode())

    def sendchunk(self, chunk):
        '''
        send a chunk. it must already be UTF8 encoded
        '''
        sent, tries = False, 0
        while not sent:
            try:
                self.client.send(chunk)
                sent = True
                tries = 0  # only abandon after several *consecutive* tries
            except BrokenPipeError:
                logging.debug('lost connection, waiting for monitor to rejoin')
                tries += 1
                if tries == 5:
                    raise
                time.sleep(3)

    def monitor(self):
        '''
        wait for input. send a PONG for every PING

        intended to run in a daemon thread

        set ircbot.terminate to True in order to shut it down

        if the server closes the connection, reconnect rather than spin
        on the empty string readline() returns at end of file. give up
        after MAXTRIES consecutive connections that never got as far as
        the server's welcome message.

        >>> import io
        >>> bot = IRCBot.__new__(IRCBot)
        >>> bot.terminate, bot.retry_delay, bot.attempts = False, 0, 0
        >>> def fake_reconnect(tries):
        ...     bot.attempts += 1
        ...     bot.stream = io.StringIO('ERROR :Closing link\\r\\n')
        >>> bot.reconnect = fake_reconnect
        >>> bot.stream = io.StringIO('')  # server already hung up
        >>> bot.monitor()
        >>> bot.attempts == MAXTRIES - 1
        True
        >>> bot.attempts = 0
        >>> bot.stream = io.StringIO(':irc.example.com 001 me :Welcome\\r\\n')
        >>> bot.terminate = True
        >>> bot.monitor()  # returns at once without reading or reconnecting
        >>> bot.attempts, bot.stream.tell()
        (0, 0)
        >>> sent = []
        >>> bot.client = type('Socket', (), {'send': lambda self, data:
        ...                                   sent.append(data)})()
        >>> def hang_up(tries):
        ...     bot.terminate = True
        >>> bot.reconnect, bot.terminate = hang_up, False
        >>> bot.stream = io.StringIO(':irc.example.com 001 me :Welcome\\r\\n')
        >>> bot.monitor()  # joins the channel only once it is welcomed
        >>> sent
        [b'JOIN #kybyz\\r\\n']
        >>> prefix = ':me!me@example.com PRIVMSG #kybyz :'
        >>> post = '{"text":"%s"}' % ('two  words ' * 60)
        >>> room = 510 - len(prefix)
        >>> bot.stream = io.StringIO(''.join(
        ...     prefix + post[i:i + room] + '\\r\\n'
        ...     for i in range(0, len(post), room)))
        >>> bot.terminate = False
        >>> bot.monitor()  # puts a post sent in several chunks back together
        >>> POSTS_QUEUE.pop() == post
        True
        '''
        # pylint: disable=too-many-statements
        logging.debug('ircbot monitoring incoming traffic')
        tries = 0
        while not self.terminate:
            received = self.readline()
            if not received:  # end of file: server closed the connection
                tries += 1
                if tries >= MAXTRIES:
                    logging.error('giving up on IRC after %d tries', tries)
                    break
                self.reconnect(tries)
                continue
            received = received.rstrip(CRLF)  # chunks can end with a space
            logging.info('received: %r, length: %d', received, len(received))
            end_message = len(received) < 510
            # make sure all words[n] references are accounted for
            # words[3] is the rest of the line, with its spacing unchanged
            words = received.split(' ', 3) + ['', '', '']
            nickname, matched = check_username(words[0])
            if words[0] == 'PING':
                pong = received.replace('I', 'O', 1).rstrip() + CRLF
                logging.info('sending: %r', pong)
                self.client.send(pong.encode())
            elif words[1] == '001':  # RPL_WELCOME: we are registered
                tries = 0
                self.join(CHANNEL)
            elif words[1] == 'JOIN' and matched:
                CACHED['irc_id'] = words[0]
                logging.info("CACHED['irc_id'] = %s", CACHED['irc_id'])
            elif words[1] == 'PRIVMSG':
                sender = nickname
                privacy = 'public' if words[2] == CHANNEL else 'private'
                logging.info('%s message received from %s:', privacy, sender)
                # chop preceding ':' from ':this is a private message'
                chunk = words[3][1:]
                CACHED[sender] += chunk.rstrip() if end_message else chunk
                # try decoding what we have so far
                # gnupg will log a warning if unsuccessful
                logging.debug('attempting to decode %s', CACHED[sender])
                text, trustlevel = decrypt(CACHED[sender].encode())
                logging.debug('text: %s, trustlevel: %s', text, trustlevel)
                # plaintext always "decodes", even with more chunks to come
                if (end_message or JSON.match(CACHED[sender])
                        or (text and trustlevel != 'unencoded')):
                    text = text or CACHED[sender][:256].encode()
                    logging.info('(ignore any warnings above from gnupg; '
                                 'the message, once complete, was '
                                 'successfully decrypted)')
                    logging.info(
                        '%s %s message from %s: %s',
                        trustlevel,
                        privacy,
                        sender,
                        text.decode().replace('<', '&lt;').replace('>', '&gt;'),
                        **TO_PAGE)
                    if JSON.match(CACHED[sender]):
                        POSTS_QUEUE.append(CACHED[sender])
                        logging.debug('appended %r to POSTS_QUEUE',
                                      CACHED[sender])
                    else:
                        logging.debug('Not JSON: %s', CACHED[sender])
                    CACHED[sender] = ''
                elif len(CACHED[sender]) > MAXSIZE:
                    logging.info(
                        'clearing overflow CACHED[%s]: %r..., length %d',
                        sender, CACHED[sender][:256], len(CACHED[sender]))
                    CACHED[sender] = ''
                else:
                    logging.debug('CACHED[%s] now %r', sender, CACHED[sender])
            clearcache()
        logging.warning('ircbot terminated from launching thread')

def test(nickname=None, realname=None):
    '''
    run a bot from the command line, for testing
    '''
    ircbot = type('IRCBot', (), {'terminate': False})()
    try:
        ircbot = IRCBot(nickname=nickname, realname=realname)
        time.sleep(TIMEOUT)
    except KeyboardInterrupt:
        logging.warning('Telling monitor to terminate')
        ircbot.terminate = True

def clearcache(maxcache=MAXCACHE):
    '''
    delete entries if CACHED size is greater than MAXCACHE

    >>> CACHED.update({':2': 'x' * 1024, ':1': 'y' * 64, ':3': 'z' * 2048})
    >>> logging.debug('sum of lengths: %d', sum(map(len,
    ...  [v for k, v in CACHED.items() if k.startswith(':')])))
    >>> logging.info('doctest CACHED.keys(): %s', list(CACHED.keys()))
    >>> clearcache(100)
    >>> {k: v for k, v in CACHED.items() if k.startswith(':')}
    {':1': 'yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy'}
    >>> len(CACHED[':1'])
    64
    '''
    logging.debug('CACHED.keys(): %s', list(CACHED.keys()))
    while sum(map(len, [v for k, v in CACHED.items()
                        if k.startswith(':')])) > maxcache:
        next_biggest = max({k: v for k, v in CACHED.items()
                            if k.startswith(':')},
                           key=lambda k: len(CACHED[k]))
        logging.debug('next_biggest: %s', next_biggest)
        logging.warning('deleting CACHED[%s] of length %d', next_biggest,
                        len(CACHED[next_biggest]))
        del CACHED[next_biggest]

if __name__ == '__main__':
    sys.argv.extend(['', ''])  # in case no args given
    test(nickname=sys.argv[1], realname=sys.argv[2])
