/* 
   sitecopy WebDAV protocol driver module
   Copyright (C) 2000-2008, Joe Orton <joe@manyfish.co.uk>
                                                                     
   This program is free software; you can redistribute it and/or modify
   it under the terms of the GNU General Public License as published by
   the Free Software Foundation; either version 2 of the License, or
   (at your option) any later version.
  
   This program is distributed in the hope that it will be useful,
   but WITHOUT ANY WARRANTY; without even the implied warranty of
   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
   GNU General Public License for more details.
  
   You should have received a copy of the GNU General Public License
   along with this program; if not, write to the Free Software
   Foundation, Inc., 675 Mass Ave, Cambridge, MA 02139, USA.

*/

#include "config.h"

#include <sys/types.h>

#include <sys/stat.h> /* For S_IXUSR */

#ifdef HAVE_STRING_H
#include <string.h>
#endif
#ifdef HAVE_STDLIB_H
#include <stdlib.h>
#endif
#ifdef HAVE_FCNTL_H
#include <fcntl.h>
#endif
#ifdef HAVE_UNISTD_H
#include <unistd.h>
#endif

#include <errno.h>

#include "common.h" /* for strerror */

#include <ne_request.h>
#include <ne_basic.h>
#include <ne_basic.h>
#include <ne_props.h>
#include <ne_string.h>
#include <ne_alloc.h>
#include <ne_uri.h>
#include <ne_auth.h>
#include <ne_dates.h>
#include <ne_socket.h>
#include <ne_locks.h>

#include "protocol.h"
#include "frontend.h"
#include "i18n.h"
#include "common.h"

struct fetch_context {
    struct proto_file **files;
    struct proto_file *tail;
    const char *root;
};


/* For the notifier API, switch out the userdata pointer passed to the
 * callback depending on whether upload or download progress is needed
 * in the UI: */
#define PROGRESS_UPLOAD_MAGIC (void *)(0x1)
#define PROGRESS_DOWNLOAD_MAGIC (void *)(0x2)

#define PROGRESS_UPLOAD ne_set_notifier(sess, notify_status, PROGRESS_UPLOAD_MAGIC)
#define PROGRESS_DOWNLOAD ne_set_notifier(sess, notify_status, PROGRESS_DOWNLOAD_MAGIC)
#define DISABLE_PROGRESS ne_set_notifier(sess, notify_status, NULL)

/* TODO:
 * not really sure whether we should be using an enum here... what
 * should the client do with resourcetypes it doesn't understand?
 * ignore them, or presume they have the same semantics as "normal"
 * resources. I really don't know.
 */
struct private {
    int iscollection;
};

#define ELM_resourcetype (NE_PROPS_STATE_TOP + 1)
#define ELM_collection (NE_PROPS_STATE_TOP + 2)

/* The element definitions for the complex prop handler. */
static const struct ne_xml_idmap fetch_elms[] = {
    { "DAV:", "resourcetype", ELM_resourcetype },
    { "DAV:", "collection", ELM_collection },
};

static const ne_propname props[] = {
    { "DAV:", "getcontentlength" },
    { "DAV:", "getlastmodified" },
    { "http://apache.org/dav/props/", "executable" },
    { "DAV:", "resourcetype" },
    { NULL }
};

/* Set session error string to 'msg: strerror(errnum)'. */
static void syserr(ne_session *sess, const char *msg, int errnum)
{
    char err[256];
    ne_set_error(sess, "%s: %s", msg, ne_strerror(errnum, err, sizeof err));
}

static int get_server_port(struct site *site)
{
    return site->http_secure ? 443 : 80;
}

static int get_proxy_port(struct site *site)
{
    return 8080;
}

/* Number of times the user is prompted for credentials before
 * authentication fails. */
#define MAX_AUTH_ATTEMPTS (3)

static int auth_common(void *userdata, fe_login_context ctx,
                       const char *realm, int attempt,
                       char *username, char *password)
{
    struct site_host *host = userdata;

    if (host->username && host->password) {
        ne_strnzcpy(username, host->username, FE_LBUFSIZ);
        ne_strnzcpy(password, host->password, FE_LBUFSIZ);
        return attempt;
    }

    /* Give up after a few wrong guesses rather than prompting
     * forever, or at once if the password came from a command. */
    if (attempt >= (host->password_command ? 1 : MAX_AUTH_ATTEMPTS))
        return -1;

    /* After a failed attempt, prompt for the username again too, in
     * case that was what was wrong. */
    if (attempt == 0 && host->username)
        ne_strnzcpy(username, host->username, FE_LBUFSIZ);
    else
        username[0] = '\0';

    return fe_login(ctx, realm, host, username, password);
}

static int 
server_auth_cb(void *userdata, const char *realm, int attempt,
	       char *username, char *password)
{
    return auth_common(userdata, fe_login_server, realm, attempt, 
		       username, password);
}

static int 
proxy_auth_cb(void *userdata, const char *realm, int attempt,
	      char *username, char *password)
{
    return auth_common(userdata, fe_login_proxy, realm, attempt, 
		       username, password);
}

/* neon notifier API callback: */
static void notify_status(void *userdata, ne_session_status status,
                          const ne_session_status_info *info)
{
    switch (status) {
    case ne_status_recving:
        if (userdata == PROGRESS_DOWNLOAD_MAGIC) {
            fe_transfer_progress(info->sr.progress, info->sr.total);
        }
        break;
    case ne_status_sending:
        if (userdata == PROGRESS_UPLOAD_MAGIC) {
            fe_transfer_progress(info->sr.progress, info->sr.total);
        }
        break;
    case ne_status_lookup:
        fe_connection(fe_namelookup, info->lu.hostname);
        break;
    case ne_status_connecting:
        fe_connection(fe_connecting, NULL);
        break;
    case ne_status_connected:
        fe_connection(fe_connected, NULL);
        break;
    default:
        break;
    }
}

static int h2s(ne_session *sess, int errcode)
{
    switch (errcode) {
    case NE_OK:
	return SITE_OK;
    case NE_AUTH:
	return SITE_AUTH;
    case NE_PROXYAUTH:
	return SITE_PROXYAUTH;
    case NE_FAILED:
	return SITE_FAILED;
    case NE_CONNECT:
	return SITE_CONNECT;
    case NE_LOOKUP:
	return SITE_LOOKUP;
    case NE_TIMEOUT:
	ne_set_error(sess, _("The connection timed out."));
	return SITE_ERRORS;
    case NE_ERROR:
    default:
	return SITE_ERRORS;
    }
}

static int init(void **session, struct site *site)
{
    ne_session *sess;
    ne_server_capabilities caps = {0};
    int ret;
    char *root;

    sess = ne_session_create(site->http_secure?"https":"http",
                             site->server.hostname, site->server.port);

    *session = sess;

    if (site->http_secure && !ne_has_support(NE_FEATURE_SSL)) {
        ne_set_error(sess, _("SSL support has not be compiled in."));
        return SITE_FAILED;
    }

    if (site->http_secure) {
        if (site_load_certificate(site)) {
            ne_set_error(sess, _("Could not load certificate `%s'."),
                         site->certfile);
            return SITE_FAILED;
        }
        ne_ssl_trust_default_ca(sess);
        ne_ssl_set_verify(sess, site_verify_certificate, site);
    }

    ne_set_notifier(sess, notify_status, NULL);

    if (site->read_timeout)
        ne_set_read_timeout(sess, site->read_timeout);
    if (site->connect_timeout)
        ne_set_connect_timeout(sess, site->connect_timeout);

    if (site->http_limit) {
        ne_set_session_flag(sess, NE_SESSFLAG_PERSIST, 0);
    }

    /* Note, this won't differentiate between xsitecopy and
     * sitecopy... maybe we should put a comment in as well. */
    ne_set_useragent(sess, PACKAGE_NAME "/" PACKAGE_VERSION);

    if (site->proxy.hostname) {
        ne_set_proxy_auth(sess, proxy_auth_cb, &site->proxy);
        ne_session_proxy(sess, site->proxy.hostname, site->proxy.port);
    }

    ne_set_server_auth(sess, server_auth_cb, &site->server);

    if (site->http_secure && site->client_cert) {
        ne_ssl_client_cert *cc;

        cc = ne_ssl_clicert_read(site->client_cert);
        if (!cc) {
            ne_set_error(sess, _("Could not read SSL client certificate '%s'."),
                         site->client_cert);
            return SITE_FAILED;
        }

        if (ne_ssl_clicert_encrypted(cc)) {
            char password[FE_LBUFSIZ];

            if (fe_decrypt_clicert(cc, password)) {
                return SITE_FAILED;
            }

            if (ne_ssl_clicert_decrypt(cc, password) != 0) {
                ne_set_error(sess, _("Could not decrypt SSL client "
                                     "certificate '%s'."), site->client_cert);
                return SITE_FAILED;
            }
        }

        ne_ssl_set_clicert(sess, cc);

        ne_ssl_clicert_free(cc);
    }

    if (site->http_tolerant) {
        /* Skip the OPTIONS, since we ignore failure anyway. */
        return SITE_OK;
    }

    root = ne_path_escape(site->remote_root);
    ret = ne_options(sess, root, &caps);
    ne_free(root);
    if (ret == NE_OK) {
        if (!caps.dav_class1) {
            ne_set_error(sess,
                            _("The server does not appear to be a WebDAV server."));
            return SITE_FAILED;
        }
        else if (site->perms != sitep_ignore && !caps.dav_executable) {
            /* Need to set permissions, but the server can't do that */
            ne_set_error(sess,
                            _("The server does not support the executable live property."));
            return SITE_FAILED;
        }
    }
    else {
        ret = h2s(sess, ret);
        if (ret == SITE_ERRORS)
            ret = SITE_FAILED;
        return ret;
    }


    return SITE_OK;
}

/* Session private key of the lock store holding the lock taken by
 * lock_site. */
#define LOCKSTORE_ID "sitecopy-lockstore"

static void finish(void *session)
{
    ne_session *sess = session;
    ne_lock_store *store = ne_get_session_private(sess, LOCKSTORE_ID);

    ne_session_destroy(sess);
    if (store)
        ne_lockstore_destroy(store);
}

static int file_move(void *session, const char *from, const char *to) 
{
    ne_session *sess = session;
    char *efrom, *eto;
    int ret;

    efrom = ne_path_escape(from);
    eto = ne_path_escape(to);

    /* Always overwrite destination. */
    ret = ne_move(sess, 1, efrom, eto);

    free(efrom);
    free(eto);
    
    return h2s(sess, ret);
}

static int file_upload(void *session, const char *local, const char *remote, 
		       int ascii)
{
    int ret, fd = open(local, O_RDONLY | OPEN_BINARY_FLAGS);
    ne_session *sess = session;
    char *eremote;

    if (fd < 0) {
	syserr(sess, _("Could not open file"), errno);
	return SITE_ERRORS;
    }
    
    eremote = ne_path_escape(remote);
    PROGRESS_UPLOAD;
    ret = ne_put(sess, eremote, fd);
    DISABLE_PROGRESS;
    free(eremote);

    (void) close(fd);

    return h2s(sess, ret);
}

/* Check that the resource at URI is unmodified since SINCE, before a
 * conditional request: returns NE_FAILED if its modification time is
 * no longer SINCE.  The modification time is compared here, as
 * file_get_modtime retrieved it, rather than by sending
 * If-Unmodified-Since alone: Apache mod_dav evaluates that header
 * against the current time before 2.4.72, and ignores it from 2.4.72.
 * On success, *ETAG is set to the resource's ETag, which must be
 * freed, or NULL if it has none. */
static int check_unmodified(ne_session *sess, const char *uri, time_t since,
                            char **etag)
{
    ne_request *req;
    const char *value;
    time_t modtime = -1;
    int ret;

    *etag = NULL;

    req = ne_request_create(sess, "HEAD", uri);
    ret = ne_request_dispatch(req);
    if (ret == NE_OK && ne_get_status(req)->klass != 2)
        ret = NE_ERROR;
    if (ret == NE_OK) {
        value = ne_get_response_header(req, "Last-Modified");
        if (value)
            modtime = ne_httpdate_parse(value);
        value = ne_get_response_header(req, "ETag");
        if (value)
            *etag = ne_strdup(value);
    }
    ne_request_destroy(req);

    if (ret == NE_OK && modtime != since)
        ret = NE_FAILED;
    if (ret != NE_OK && *etag) {
        ne_free(*etag);
        *etag = NULL;
    }

    return ret;
}

/* Make REQ conditional on the resource being unchanged since
 * check_unmodified saw it, so that a change made in between is refused
 * too: on its ETag ETAG if that is strong, or if there is no ETag, on
 * its modification time SINCE.  A weak ETag (Apache gives one for a
 * file modified within the last second) can't be used with If-Match,
 * and a server giving ETags may be Apache, which mishandles
 * If-Unmodified-Since, so then the request is unconditional, relying
 * on the check alone.  Frees ETAG. */
static void add_unmodified_header(ne_request *req, char *etag, time_t since)
{
    if (etag == NULL) {
        char *date = ne_rfc1123_date(since);

        ne_add_request_header(req, "If-Unmodified-Since", date);
        ne_free(date);
    }
    else {
        if (etag[0] == '"')
            ne_add_request_header(req, "If-Match", etag);
        ne_free(etag);
    }
}

/* Dispatch the conditional request REQ, then destroy it.  Returns
 * NE_FAILED if the condition failed. */
static int dispatch_conditional(ne_request *req)
{
    int ret = ne_request_dispatch(req);

    if (ret == NE_OK) {
        if (ne_get_status(req)->code == 412)
            ret = NE_FAILED;
        else if (ne_get_status(req)->klass != 2)
            ret = NE_ERROR;
    }

    ne_request_destroy(req);

    return ret;
}

/* Conditional PUT to URI from FD: fails with NE_FAILED if the
 * resource's modification time is no longer SINCE. */
static int put_if_unmodified(ne_session *sess, const char *uri, int fd,
                             time_t since)
{
    ne_request *req;
    char *etag;
    struct stat st;
    int ret;

    if (fstat(fd, &st) < 0) {
        int errnum = errno;

        ne_set_error(sess, _("Could not stat file: %s"), strerror(errnum));
        return NE_ERROR;
    }

    ret = check_unmodified(sess, uri, since, &etag);
    if (ret != NE_OK)
        return ret;

    req = ne_request_create(sess, "PUT", uri);
    add_unmodified_header(req, etag, since);
    /* Use any lock taken by lock_site, as ne_put does. */
    ne_lock_using_resource(req, uri, 0);
    ne_lock_using_parent(req, uri);
    ne_set_request_body_fd(req, fd, 0, st.st_size);

    return dispatch_conditional(req);
}

/* Conditional DELETE of URI: fails with NE_FAILED if the resource's
 * modification time is no longer SINCE. */
static int delete_if_unmodified(ne_session *sess, const char *uri,
                                time_t since)
{
    ne_request *req;
    char *etag;
    int ret;

    ret = check_unmodified(sess, uri, since, &etag);
    if (ret != NE_OK)
        return ret;

    req = ne_request_create(sess, "DELETE", uri);
    add_unmodified_header(req, etag, since);
    /* Use any lock taken by lock_site, as ne_delete does. */
    ne_lock_using_resource(req, uri, NE_DEPTH_INFINITE);
    ne_lock_using_parent(req, uri);

    return dispatch_conditional(req);
}

static int file_upload_cond(void *session, const char *local,
                            const char *remote, int ascii, time_t t)
{
    ne_session *sess = session;
    int ret, fd = open(local, O_RDONLY | OPEN_BINARY_FLAGS);
    char *eremote;

    if (fd < 0) {
        syserr(sess, _("Could not open file"), errno);
        return SITE_ERRORS;
    }

    eremote = ne_path_escape(remote);
    PROGRESS_UPLOAD;
    ret = h2s(sess, put_if_unmodified(sess, eremote, fd, t));
    DISABLE_PROGRESS;
    ne_free(eremote);

    (void) close(fd);

    return ret;
}

static int file_get_modtime(void *session, const char *remote, time_t *modtime)
{
    ne_session *sess = session;
    int ret;
    char *eremote;
 
    eremote = ne_path_escape(remote);
    ret = ne_getmodtime(sess,eremote,modtime);
    free(eremote);

    return h2s(sess, ret);
}
    
static int file_download(void *session, const char *local, const char *remote,
			 int ascii) 
{
    ne_session *sess = session;
    int ret, fd = open(local,
		       O_TRUNC | O_CREAT | O_WRONLY | OPEN_BINARY_FLAGS, 0644);
    char *eremote;

    if (fd < 0) {
	syserr(sess, _("Could not open file"), errno);
	return SITE_ERRORS;
    }

    eremote = ne_path_escape(remote);
    PROGRESS_DOWNLOAD;
    ret = h2s(sess, ne_get(sess, eremote, fd));
    DISABLE_PROGRESS;
    free(eremote);
    
    if (close(fd)) {
	ret = SITE_ERRORS;
    }
    
    return ret;
}

static int file_read(void *session, const char *remote, 
		     ne_block_reader reader, void *userdata) 
{
    ne_session *sess = session;
    int ret;
    char *eremote;
    ssize_t bytes;
    ne_request *req;

    eremote = ne_path_escape(remote);    
    req = ne_request_create(sess, "GET", eremote);
    PROGRESS_DOWNLOAD;
    do {
	char buf[BUFSIZ];
	ret = ne_begin_request(req);
	if (ret != NE_OK) break;
	while ((bytes = ne_read_response_block(req, buf, sizeof buf)) > 0)
	    reader(userdata, buf, bytes);
	if (bytes < 0)
	    ret = NE_ERROR;
	else
	    ret = ne_end_request(req);
    } while (ret == NE_RETRY);
    DISABLE_PROGRESS;
    free(eremote);

    return h2s(sess, ret);
}

static int file_delete(void *session, const char *remote) 
{
    ne_session *sess = session;
    char *eremote = ne_path_escape(remote);
    int ret = ne_delete(sess, eremote);

    free(eremote);
    return h2s(sess, ret);
}

static int file_delete_cond(void *session, const char *remote, time_t t)
{
    ne_session *sess = session;
    char *eremote = ne_path_escape(remote);
    int ret = h2s(sess, delete_if_unmodified(sess, eremote, t));

    ne_free(eremote);
    return ret;
}

static int file_chmod(void *session, const char *remote, mode_t mode) 
{
    ne_session *sess = session;
    static const ne_propname execprop = 
    { "http://apache.org/dav/props/", "executable" };
    /* Use a single operation; set the executable property to... */
    ne_proppatch_operation ops[] = { 
	{ &execprop, ne_propset, NULL }, { NULL } 
    };
    char *eremote = ne_path_escape(remote);
    int ret;
    
    /* True or false, depending... */
    if (mode & S_IXUSR) {
	ops[0].value = "T";
    } else {
	ops[0].value = "F";
    }

    ret = ne_proppatch(sess, eremote, ops);
    free(eremote);

    return h2s(sess, ret);
}

/* Returns escaped path string for a directory. */
static char *coll_escape(const char *dirname)
{
    char *ret = ne_path_escape(dirname);

    if (!ne_path_has_trailing_slash(ret)) {
        char *slashed = ne_concat(ret, "/", NULL);

        ne_free(ret);
        ret = slashed;
    }
    return ret;
}

static int dir_create(void *session, const char *dirname)
{
    ne_session *sess = session;
    char *edirname = coll_escape(dirname);
    int ret = ne_mkcol(sess, edirname);
    free(edirname);
    return h2s(sess, ret);
}

/* What a PROPFIND on a collection found, for coll_check_empty. */
struct coll_contents {
    const char *path; /* unescaped path of the collection */
    int found_self; /* the collection itself was listed */
    int found_member; /* something else was listed */
};

/* Record in USERDATA, a struct coll_contents, that the resource URI
 * was listed in the response to a PROPFIND.  Returns NULL, as there is
 * no private data for the resource.  This is an
 * ne_props_create_complex callback rather than an ne_props_result,
 * which is not invoked for a resource for which the server gives only
 * an error. */
static void *coll_resource(void *userdata, const ne_uri *uri)
{
    struct coll_contents *contents = userdata;
    char *path = ne_path_unescape(uri->path);

    /* Anything which isn't known to be the collection itself, such as
     * a path which can't be unescaped, is taken to be a member. */
    if (path && ne_path_compare(path, contents->path) == 0)
        contents->found_self = 1;
    else
        contents->found_member = 1;

    if (path)
        ne_free(path);

    return NULL;
}

/* Check that the collection DIRNAME, of escaped path EDIRNAME, is
 * empty.  Returns NE_OK if so, or else an NE_* error code with the
 * session error set; it is an error if the server does not list the
 * collection. */
static int coll_check_empty(ne_session *sess, const char *dirname,
                            const char *edirname)
{
    static const ne_propname restype[] = {
        { "DAV:", "resourcetype" },
        { NULL }
    };
    struct coll_contents contents = { dirname, 0, 0 };
    ne_propfind_handler *ph;
    int ret;

    ph = ne_propfind_create(sess, edirname, NE_DEPTH_ONE);
    ne_propfind_set_private(ph, coll_resource, NULL, &contents);
    ret = ne_propfind_named(ph, restype, NULL, NULL);
    ne_propfind_destroy(ph);

    if (ret == NE_OK && contents.found_member) {
        ne_set_error(sess, _("Directory is not empty on the server"));
        ret = NE_ERROR;
    }
    else if (ret == NE_OK && !contents.found_self) {
        ne_set_error(sess, _("Could not check that the directory is empty"));
        ret = NE_ERROR;
    }

    return ret;
}

/* Delete the directory DIRNAME, returning a SITE_* code: fails if it
 * is not empty.  DELETE on a collection removes everything below it
 * (RFC 4918, section 9.6), which may include files sitecopy doesn't
 * know about, so this is checked first. */
static int dir_remove(void *session, const char *dirname)
{
    ne_session *sess = session;
    char *edirname = coll_escape(dirname);
    int ret = coll_check_empty(sess, dirname, edirname);

    if (ret == NE_OK)
        ret = ne_delete(sess, edirname);

    ne_free(edirname);
    return h2s(sess, ret);
}

/* Insert the file in the list in the appropriate position (keeping it
 * sorted). */
static void insert_file(struct fetch_context *ctx, struct proto_file *file)
{
    if (ctx->tail) {
        ctx->tail->next = file;
    } else {
        (*ctx->files) = file;
    }
    ctx->tail = file;
    file->next = NULL;
}

static void pfind_results(void *userdata, const ne_uri *uri,
			  const ne_prop_result_set *set)
{
    struct fetch_context *ctx = userdata;
    struct private *private = ne_propset_private(set);
    const char *clength = NULL, *modtime = NULL, *isexec = NULL;
    struct proto_file *file;
    int iscoll;
    char *uhref;

    iscoll = private->iscollection;
    uhref = ne_path_unescape(uri->path);

    NE_DEBUG(NE_DBG_HTTP, "URI: [%s]: ", uhref);

    if (!ne_path_childof(ctx->root, uhref)) {
	/* URI not a child of the root collection...  ignore this
	 * resource */
	NE_DEBUG(NE_DBG_HTTP, "not child of root collection!\n");
	return;
    }
   
    NE_DEBUG(NE_DBG_HTTP, "okay.\n");

    if (!iscoll) {
	const ne_status *status = NULL;

	clength = ne_propset_value(set, &props[0]);    
	modtime = ne_propset_value(set, &props[1]);
	isexec = ne_propset_value(set, &props[2]);
	
	if (clength == NULL)
	    status = ne_propset_status(set, &props[0]);
	if (modtime == NULL)
	    status = ne_propset_status(set, &props[1]);

	if (clength == NULL || modtime == NULL) {
	    fe_warning(_("Could not access resource"), uhref, 
		       status?status->reason_phrase:NULL);
	    return;
	}

    }

    file = ne_calloc(sizeof(struct proto_file));
    file->filename = ne_strdup(uhref+strlen(ctx->root));
    
    if (iscoll) {
	file->type = proto_dir;

	/* Strip the trailing slash if it has one. */
	if (ne_path_has_trailing_slash(file->filename)) {
	    file->filename[strlen(file->filename) - 1] = '\0';
	}

    } else {
	file->type = proto_file;
	file->size = atoi(clength);
	file->modtime = modtime?ne_httpdate_parse(modtime):0;
	if (isexec && ne_strcasecmp(isexec, "T") == 0) {
	    file->mode = 0755;
	} else {
	    file->mode = 0644;
	}
    }

    /* Insert the file into the files list. */
    insert_file(ctx, file);
}

static int start_element(void *userdata, int parent,
                         const char *nspace, const char *name,
                         const char **atts)
{
    ne_propfind_handler *handler = userdata;
    struct private *priv = ne_propfind_current_private(handler);
    int state;

    state = ne_xml_mapid(fetch_elms, NE_XML_MAPLEN(fetch_elms), nspace, name);

    if (parent == NE_207_STATE_PROP && state == ELM_resourcetype)
        return ELM_resourcetype;
    
    if (parent == ELM_resourcetype && state == ELM_collection)
        priv->iscollection = 1;

    return NE_XML_DECLINE;
}

/* Creates the private structure. */
static void *create_private(void *userdata, const ne_uri *uri)
{
    return ne_calloc(sizeof(struct private));
}

static void destroy_private(void *userdata, void *private)
{
    struct private *priv = private;

    ne_free(priv);
}

/* TODO: optimize: only ask for lastmod + executable when we really
 * need them: it does waste bandwidth and time to ask for executable
 * when we don't want it, since it forces a 404 propstat for each
 * non-collection resource if it is not defined.  */
static int fetch_list(void *session, const char *dirname, int need_modtimes,
                      struct proto_file **files) 
{
    ne_session *sess = session;
    int ret;
    struct fetch_context ctx;
    ne_propfind_handler *ph;
    char *edirname = ne_path_escape(dirname);

    ctx.root = dirname;
    ctx.files = files;
    ctx.tail = NULL;
    ph = ne_propfind_create(sess, edirname, NE_DEPTH_ONE);

    /* The complex props. */
    ne_propfind_set_private(ph, create_private, destroy_private, NULL);

    /* Register the handler for the complex props. */
    ne_xml_push_handler(ne_propfind_get_parser(ph), start_element, NULL, NULL, ph);

    ret = ne_propfind_named(ph, props, pfind_results, &ctx);

    free(edirname);

    return h2s(sess,ret);
}

static int unimp_link2(void *session, const char *l, const char *target)
{
    ne_session *sess = session;
    ne_set_error(sess, "Operation not supported");
    return SITE_UNSUPPORTED;
}
 
static int unimp_link1(void *session, const char *l)
{
    ne_session *sess = session;
    ne_set_error(sess, "Operation not supported");
    return SITE_UNSUPPORTED;
}


/* The timeout requested for the lock on the site, in seconds: long
 * enough for any update, while a lock left by a run which was killed
 * does not stay forever. */
#define LOCK_TIMEOUT (24 * 60 * 60)

/* Take an exclusive, depth-infinity write lock on the collection
 * 'root', for lock_site in the driver interface.  The lock is kept in
 * a lock store registered with the session, which adds the lock token
 * to the requests made while it is held, and is released by
 * unlock_site, or destroyed with the session by finish. */
static int lock_site(void *session, const char *root, char **token)
{
    ne_session *sess = session;
    ne_lock_store *store;
    struct ne_lock *lock;
    int ret;

    lock = ne_lock_create();
    ne_fill_server_uri(sess, &lock->uri);
    lock->uri.path = ne_path_escape(root);
    lock->depth = NE_DEPTH_INFINITE;
    lock->scope = ne_lockscope_exclusive;
    lock->type = ne_locktype_write;
    lock->timeout = LOCK_TIMEOUT;
    lock->owner = ne_strdup(PACKAGE_NAME);

    ret = ne_lock(sess, lock);
    if (ret != NE_OK) {
        char *err = ne_strdup(ne_get_error(sess));

        ne_set_error(sess, _("Could not lock `%s': %s"), root, err);
        ne_free(err);
        ne_lock_destroy(lock);
        ret = h2s(sess, ret);
        return ret == SITE_ERRORS ? SITE_FAILED : ret;
    }

    /* The lock store adds the lock token to each request which
     * changes the site. */
    store = ne_lockstore_create();
    ne_lockstore_register(store, sess);
    ne_lockstore_add(store, lock);
    ne_set_session_private(sess, LOCKSTORE_ID, store);

    *token = ne_strdup(lock->token);

    return SITE_OK;
}

static int unlock_site(void *session)
{
    ne_session *sess = session;
    ne_lock_store *store = ne_get_session_private(sess, LOCKSTORE_ID);
    struct ne_lock *lock = store ? ne_lockstore_first(store) : NULL;
    int ret;

    if (lock == NULL)
        return SITE_OK;

    ret = ne_unlock(sess, lock);
    if (ret != NE_OK) {
        char *err = ne_strdup(ne_get_error(sess));

        ne_set_error(sess, _("Could not unlock `%s': %s"),
                     lock->uri.path, err);
        ne_free(err);
        ret = h2s(sess, ret);
        return ret == SITE_ERRORS ? SITE_FAILED : ret;
    }

    ne_lockstore_remove(store, lock);
    ne_lock_destroy(lock);

    return SITE_OK;
}

static const char *error(void *session) 
{
    ne_session *sess = session;
    return ne_get_error(sess);
}

/* The WebDAV protocol driver */
const struct proto_driver dav_driver = {
    PROTO_MODTIMES_IN_LIST,
    init,
    finish,
    file_move,
    file_upload,
    file_upload_cond,
    file_get_modtime,
    file_download,
    file_read,
    file_delete,
    file_delete_cond,
    file_chmod,
    dir_create,
    dir_remove,
    unimp_link2, /* create link */
    unimp_link2, /* change link target */
    unimp_link1, /* delete link */
    fetch_list,
    error,
    get_server_port,
    get_proxy_port,
    "WebDAV",
    lock_site,
    unlock_site
};
