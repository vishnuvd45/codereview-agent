'use strict';

/**
 * WebSocket gateway: pushes order and chat events to browsers.
 *
 * Browser -> gateway:  {"type": "subscribe" | "unsubscribe", "channel": "orders:<shopId>" | "chat:<roomId>"}
 *                      {"type": "chat", "channel": "chat:<roomId>", "text": "..."}
 * Gateway -> browser:  {"type": "event", "channel": "...", "data": {...}}, {"type": "error", "message": "..."}
 */

const { randomUUID } = require('node:crypto');
const { WebSocketServer, WebSocket } = require('ws');

const { sessionFromRequest } = require('./sessions');
const { bus } = require('./bus');
const { canReadShop, isRoomMember, saveMessage, recentMessages } = require('./access');
const { logger } = require('./logger');

const HEARTBEAT_MS = 30_000;
const MAX_PAYLOAD = 16 * 1024;
const MAX_CHANNELS = 50;
const MAX_BUFFERED = 1024 * 1024;
const MAX_TEXT = 2000;
const CHANNEL = /^(orders|chat):([A-Za-z0-9-]{1,64})$/;

function send(socket, message) {
  if (socket.readyState !== WebSocket.OPEN) {
    return false;
  }
  if (socket.bufferedAmount > MAX_BUFFERED) {
    logger.warn({ connection: socket.id }, 'a client reads too slowly and is disconnected');
    socket.terminate();
    return false;
  }
  socket.send(JSON.stringify(message));
  return true;
}

function sendError(socket, message) {
  send(socket, { type: 'error', message });
}

class Connection {
  constructor(socket, user) {
    this.id = randomUUID();
    this.socket = socket;
    this.user = user;
    this.channels = new Map();
    this.alive = true;
    this.connectedAt = Date.now();
    socket.id = this.id;
  }

  listen(channel) {
    if (this.channels.has(channel)) {
      return;
    }
    const handler = (data) => send(this.socket, { type: 'event', channel, data });
    bus.on(channel, handler);
    this.channels.set(channel, handler);
  }

  drop(channel) {
    const handler = this.channels.get(channel);
    if (!handler) {
      return false;
    }
    bus.off(channel, handler);
    this.channels.delete(channel);
    return true;
  }
}

class Gateway {
  constructor({ server, path = '/ws', heartbeatMs = HEARTBEAT_MS }) {
    this.heartbeatMs = heartbeatMs;
    this.connections = new Map();
    this.wss = new WebSocketServer({ noServer: true, maxPayload: MAX_PAYLOAD });
    this.server = server;
    this.path = path;
    this.onUpgrade = this.onUpgrade.bind(this);
    server.on('upgrade', this.onUpgrade);
  }

  // -------------------------------------------------------------- connect

  async onUpgrade(req, socket, head) {
    socket.on('error', (err) => logger.debug({ err }, 'error during the upgrade'));
    const [pathname] = req.url.split('?');
    if (pathname !== this.path) {
      socket.end('HTTP/1.1 404 Not Found\r\n\r\n');
      return;
    }
    try {
      // checks the session cookie and that Origin is one of our own sites
      const user = await sessionFromRequest(req);
      if (!user) {
        socket.end('HTTP/1.1 401 Unauthorized\r\n\r\n');
        return;
      }
      this.wss.handleUpgrade(req, socket, head, (ws) => this.onConnection(ws, user));
    } catch (err) {
      logger.error({ err }, 'the session of a new connection could not be checked');
      socket.end('HTTP/1.1 503 Service Unavailable\r\n\r\n');
    }
  }

  onConnection(socket, user) {
    const connection = new Connection(socket, user);
    this.connections.set(connection.id, connection);
    logger.info({ connection: connection.id, user: user.id }, 'connected');

    const timer = setInterval(() => {
      if (!connection.alive) {
        socket.terminate();
        return;
      }
      connection.alive = false;
      socket.ping();
    }, this.heartbeatMs);

    socket.on('pong', () => {
      connection.alive = true;
    });

    socket.on('message', async (raw) => {
      const message = JSON.parse(raw.toString());
      try {
        await this.onMessage(connection, message);
      } catch (err) {
        logger.error({ err, connection: connection.id }, 'a message could not be handled');
        sendError(socket, 'internal error');
      }
    });

    socket.on('close', (code) => {
      clearInterval(timer);
      this.connections.delete(connection.id);
      const seconds = Math.round((Date.now() - connection.connectedAt) / 1000);
      logger.info({ connection: connection.id, code, seconds }, 'disconnected');
    });

    socket.on('error', (err) => {
      logger.warn({ err, connection: connection.id }, 'connection error');
    });

    send(socket, { type: 'hello', connection: connection.id });
  }

  // -------------------------------------------------------------- messages

  async onMessage(connection, message) {
    if (message === null || typeof message !== 'object') {
      sendError(connection.socket, 'a message must be an object');
      return;
    }
    switch (message.type) {
      case 'subscribe':
        await this.subscribe(connection, message.channel);
        break;
      case 'unsubscribe':
        this.unsubscribe(connection, message.channel);
        break;
      case 'chat':
        await this.chat(connection, message.channel, message.text);
        break;
      default:
        sendError(connection.socket, 'unknown message type');
    }
  }

  async subscribe(connection, channel) {
    const { socket, user } = connection;
    const match = CHANNEL.exec(channel);
    if (!match) {
      sendError(socket, 'unknown channel');
      return;
    }
    if (connection.channels.size >= MAX_CHANNELS) {
      sendError(socket, 'too many channels');
      return;
    }
    const [, kind, id] = match;
    if (kind === 'orders' && !(await canReadShop(user.id, id))) {
      sendError(socket, 'you have no access to this channel');
      return;
    }
    const history = kind === 'chat' ? await recentMessages(id, 50) : [];
    if (socket.readyState !== WebSocket.OPEN) {
      return;
    }
    connection.listen(channel);
    send(socket, { type: 'subscribed', channel, history });
  }

  unsubscribe(connection, channel) {
    if (connection.drop(channel)) {
      send(connection.socket, { type: 'unsubscribed', channel });
    } else {
      sendError(connection.socket, 'not subscribed');
    }
  }

  async chat(connection, channel, text) {
    const { socket, user } = connection;
    const match = CHANNEL.exec(channel);
    if (!match || match[1] !== 'chat') {
      sendError(socket, 'unknown channel');
      return;
    }
    if (typeof text !== 'string' || !text.trim() || text.length > MAX_TEXT) {
      sendError(socket, `a chat message has 1 to ${MAX_TEXT} characters`);
      return;
    }
    if (!(await isRoomMember(user.id, match[2]))) {
      sendError(socket, 'you are not a member of this room');
      return;
    }
    const saved = await saveMessage({ roomId: match[2], authorId: user.id, text: text.trim() });
    bus.emit(channel, { id: saved.id, author: user.name, text: saved.text, at: saved.createdAt });
  }

  // -------------------------------------------------------------- operation

  stats() {
    let channels = 0;
    for (const connection of this.connections.values()) {
      channels += connection.channels.size;
    }
    return { connections: this.connections.size, channels };
  }

  /** Ends every connection of a user, for example after "log out everywhere". */
  disconnectUser(userId) {
    let count = 0;
    for (const connection of this.connections.values()) {
      if (connection.user.id === userId) {
        connection.socket.close(4001, 'logged out');
        count += 1;
      }
    }
    return count;
  }

  /** Stops accepting connections and gives clients five seconds to close. */
  async close() {
    this.server.off('upgrade', this.onUpgrade);
    for (const { socket } of this.connections.values()) {
      socket.close(1001, 'the server restarts');
    }
    const deadline = Date.now() + 5000;
    while (this.connections.size > 0 && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    for (const { socket } of this.connections.values()) {
      socket.terminate();
    }
    await new Promise((resolve) => this.wss.close(resolve));
  }
}

module.exports = { Gateway };
