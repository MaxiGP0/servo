// Best-effort MSE/playback tracing for the prototype smoke test.
// Wrapped in try/catch so it can never break the page under test.
(function () {
  try {
    window.__mseTrace = [];
    var trace = window.__mseTrace;
    function push(msg) {
      try {
        if (trace.length < 200) trace.push(msg);
      } catch (e) {}
    }
    if (typeof URL !== 'undefined' && URL.createObjectURL) {
      var origCreateObjectURL = URL.createObjectURL;
      URL.createObjectURL = function (obj) {
        var name = 'unknown';
        try {
          name = (obj && obj.constructor && obj.constructor.name) || typeof obj;
        } catch (e) {}
        var u = origCreateObjectURL.call(this, obj);
        push('createObjectURL(' + name + ') -> ' + u);
        return u;
      };
    }
    if (typeof MediaSource !== 'undefined' && MediaSource.prototype && MediaSource.prototype.addSourceBuffer) {
      var origAddSourceBuffer = MediaSource.prototype.addSourceBuffer;
      MediaSource.prototype.addSourceBuffer = function (type) {
        push('addSourceBuffer("' + type + '")');
        try {
          var sb = origAddSourceBuffer.apply(this, arguments);
          push('addSourceBuffer ok, readyState=' + this.readyState);
          try {
            var shortType = String(type).slice(0, 14);
            ['updatestart', 'update', 'updateend', 'error', 'abort'].forEach(function (ev) {
              sb.addEventListener(ev, function () {
                push('sb[' + shortType + '] ' + ev + ' updating=' + sb.updating + ' ranges=' + (sb.buffered ? sb.buffered.length : '?'));
              });
            });
          } catch (e2) {}
          return sb;
        } catch (e) {
          push('addSourceBuffer threw: ' + e);
          throw e;
        }
      };
      if (MediaSource.prototype.endOfStream) {
        var origEndOfStream = MediaSource.prototype.endOfStream;
        MediaSource.prototype.endOfStream = function () {
          push('endOfStream()');
          try {
            var r = origEndOfStream.apply(this, arguments);
            push('endOfStream ok, readyState=' + this.readyState);
            return r;
          } catch (e) {
            push('endOfStream threw: ' + e);
            throw e;
          }
        };
      }
    }
    if (typeof SourceBuffer !== 'undefined' && SourceBuffer.prototype.appendBuffer) {
      var origAppendBuffer = SourceBuffer.prototype.appendBuffer;
      SourceBuffer.prototype.appendBuffer = function (data) {
        var len = -1;
        try { len = data.byteLength; } catch (e) {}
        push('appendBuffer(' + len + ' bytes)');
        try {
          var rr = origAppendBuffer.apply(this, arguments);
          push('appendBuffer returned ok');
          return rr;
        } catch (e) {
          push('appendBuffer threw: ' + e);
          throw e;
        }
      };
    }
    if (typeof HTMLMediaElement !== 'undefined' && HTMLMediaElement.prototype.play) {
      var origPlay = HTMLMediaElement.prototype.play;
      HTMLMediaElement.prototype.play = function () {
        var self = this;
        push('video.play() called (src=' + String(self.currentSrc || self.src || '').slice(0, 80) + ')');
        try {
          var p = origPlay.apply(this, arguments);
          if (p && p.then) {
            p.then(function () { push('video.play() resolved'); }, function (e) { push('video.play() rejected: ' + e); });
          }
          return p;
        } catch (e) {
          push('video.play() threw: ' + e);
          throw e;
        }
      };
    }
    if (typeof HTMLMediaElement !== 'undefined' && HTMLMediaElement.prototype.load) {
      var origLoad = HTMLMediaElement.prototype.load;
      HTMLMediaElement.prototype.load = function () {
        push('video.load() called (src=' + String(this.currentSrc || this.src || '').slice(0, 80) + ')');
        return origLoad.apply(this, arguments);
      };
    }
  } catch (e) {}
})();
