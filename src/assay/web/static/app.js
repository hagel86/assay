// The review app's script: the only one a page may load (see the app's policy).
//
// It does one thing. As a reviewer types a statement, it asks the app what the draft would
// make — the diff against the statement, and a HINT of where the draft shows the fix — and
// writes the answer as text, never as markup: each line of the diff in an element of its
// own, named by its kind. What became of the asking is said in one line of its own, the
// status line, which a screen reader speaks as it changes: the diff and the hints are not
// spoken as they change, or the whole diff would be read again at every pause. The hint
// blocks nothing: only the Save button submits, and it is the reviewer's. Nothing here reads
// or stores a credential.

(function () {
  "use strict";

  var draft = document.getElementById("draft");
  var button = document.getElementById("preview");
  if (!draft || !button) {
    return;
  }
  var diff = document.getElementById("diff");
  var hints = document.getElementById("hints");
  var status = document.getElementById("preview-status");
  var form = draft.form;
  var waiting = null;
  var asking = false;
  var KINDS = ["header", "hunk", "add", "del", "context"];  // the kinds a diff's line has

  function lineOf(line) {
    // a line's kind names its class when it is one of the five, and is context otherwise
    var kind = line && KINDS.indexOf(line.kind) !== -1 ? line.kind : "context";
    var element = document.createElement("span");
    element.className = "diff-line diff-" + kind;
    element.textContent = line.text;
    return element;
  }

  function show(answer) {
    if (answer.diff_lines) {
      diff.replaceChildren.apply(diff, answer.diff_lines.map(lineOf));
    } else {
      diff.textContent = answer.diff || "";
    }
    var items = (answer.hints || []).map(function (hint) {
      var item = document.createElement("li");
      item.textContent = hint.kind + " (" + hint.detail + ")";
      return item;
    });
    hints.replaceChildren.apply(hints, items);
    status.textContent = "Preview updated.";
  }

  function say(text) {
    // what an earlier draft showed is taken away, and what became of this one is said
    diff.textContent = "";
    hints.replaceChildren();
    status.textContent = text;
  }

  function preview() {
    if (asking) {
      return;
    }
    asking = true;
    var body = new URLSearchParams(new FormData(form));
    fetch(form.action + "/preview", { method: "POST", body: body })
      .then(function (response) {
        return response.json();
      })
      .then(function (answer) {
        if (answer.error) {
          say(answer.error);
        } else {
          show(answer);
        }
      })
      .catch(function () {
        say("The preview could not be asked for.");
      })
      .finally(function () {
        asking = false;
      });
  }

  draft.addEventListener("input", function () {
    clearTimeout(waiting);
    waiting = setTimeout(preview, 400);
  });
  button.addEventListener("click", preview);
})();
