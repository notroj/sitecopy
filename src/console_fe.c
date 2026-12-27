/* 
   sitecopy, for managing remote web sites.
   Copyright (C) 1998-2008, Joe Orton <joe@manyfish.co.uk>
                                                                     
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

/* This is the console front end for sitecopy.
 * TODO: Some of the configuration stuff should be moved out of here. */

#include <config.h>

#include <sys/types.h>

#include <sys/param.h>
#include <sys/stat.h>

#include <stdio.h>
#include <stdarg.h>
#ifdef HAVE_STRING_H
#include <string.h>
#endif
#ifdef HAVE_STRINGS_H
#include <strings.h>
#endif 
#ifdef HAVE_STDLIB_H
#include <stdlib.h>
#endif
#ifdef HAVE_UNISTD_H
#include <unistd.h>
#endif
#ifdef HAVE_ERRNO_H
#include <errno.h>
#endif
#include <limits.h>

#ifdef HAVE_LOCALE_H
#include <locale.h>
#endif
#ifdef HAVE_LANGINFO_H
#include <langinfo.h>
#endif
#ifdef HAVE_SYS_TIME_H
#include <sys/time.h>
#endif
#ifdef HAVE_SYS_IOCTL_H
#include <sys/ioctl.h>
#endif
#include <wchar.h>

#include <assert.h>
#include <signal.h>
#include <time.h>
#include <ctype.h>

#include <getopt.h>

#include <ne_string.h> /* for ne_shave */
#include <ne_utils.h> /* for ne_debug_* */
#include <ne_alloc.h>

#include "basename.h"
#include "i18n.h"
#include "frontend.h"
#include "sites.h"
#include "rcfile.h"
#include "common.h"

/* From lib/yesno.c */
int yesno(void);

/* The maximum number of sites which can be specified on the command
 * line */

#define MAXSITES 20

static enum action {
    action_list,
    action_synch,
    action_fetch,
    action_update,
    action_verify,
    action_catchup,
    action_init,
    action_view,
    action_none
} action;

#define A_LOCAL (1 << 2)
#define A_STORED (1 << 3)
#define A_COND_STORED (A_STORED | (1 << 4))
#define A_WRITES (1 << 5)

static struct action_info {
    /* The stem verb: used to form phrases like: "Update the site".
     * Should be capitalized, since it will be used at the beginning of
     * sentences. */
    const char *verb; 
    /* The present participle of the verb (I think?), used to form a
     * phrase like: "I am <doing> the site." */
    const char *doing; 
    /* What the action operates on, used to form a phrase like:
     *  "I am <doing> the <subject> site." */
    const char *subject;
    /* Flags;
     *  A_LOCAL -> must read local state before operation.
     *  A_STORED -> must read stored state before operation.
     *  A_COND_STORED -> read stored state if there is any, otherwise ignore it.
     *  A_WRITES -> writes the stored state, so takes the lock guarding
     *              the storage file.
     */
    unsigned int flags;
} actions[] = {
    { N_("Show changes to"), N_("showing changes to"), N_("local"), A_LOCAL | A_STORED },
    { N_("Synchronize"), N_("synchronizing"), N_("local"), A_LOCAL | A_STORED },
    /* TODO: fetch really only needs local state if we're using
     * state_timesize, to fudge the modtimes.
     * And we only need A_STORED if we're using state_timesize AND
     * safe mode. */
    { N_("Fetch"), N_("fetching"), N_("remote"),
      A_LOCAL | A_COND_STORED | A_WRITES },
    { N_("Update"), N_("updating"), N_("remote"),
      A_LOCAL | A_STORED | A_WRITES },
    { N_("Verify"), N_("verifying"), N_("remote"), A_STORED },
    { N_("Catch up"), N_("catching up"), N_("stored"), A_LOCAL | A_WRITES },
    { N_("Initialize"), N_("initializing"), N_("stored"), A_WRITES },
    { NULL, NULL, NULL, 0 }
};

/* The short program name, basename(argv[0]) */
static const char *progname;

/* the sites specified on the command line */
static const char *sitenames[MAXSITES]; 
static int numsites; /* the number of sites specified */
static struct site *current_site; /* this is used to save the state if we
				   * get signalled mid-update */

static ne_off_t upload_total, upload_sofar;
static int in_transfer;

/* Set by the signal handler when the operation should stop. */
static volatile sig_atomic_t interrupted;

/* Driver used for --dry-run. */
extern const struct proto_driver null_driver;

/* User-specified options */
static int quiet; /* How quiet do they want us to be? */
static int allsites, /* Do they want all sites to be operated on? */
    listflat, /* Do they want the 'flat' list style */
    show_progress, /* Do they want the %-complete messages */
    prompting, /* Did they say --prompting? */
    keepgoing, /* Did they say --keep-going? */
    dry_run;   /* Did they say --dry-run? */

/* Functions prototypes */
static void init(int, char **);
static void parse_cmdline(int, char **);
static int act_on_site(struct site *site, enum action act);
static int verify_sites(struct site *sites, enum action act);
int main(int, char **);
static void usage(void);
static void version(void);
static void list_site_changes(struct site *);
static int list_site_definitions(struct site *);
static void init_sites(void);
static void print_banner(struct site *site, enum action act);

/* Width of the bar in cells. */
#define BAR_WIDTH 24

/* The label is cut short rather than given fewer columns than this. */
#define BAR_LABEL_MIN 16

/* On a terminal narrower than this, dots are used. */
#define BAR_MIN_COLUMNS 20

static int bar_usable = -1; /* Non-zero if the terminal can show a bar. */
static int bar_utf8, bar_colour;
static char *bar_label; /* Label of the transfer in progress, or NULL. */
static int bar_drawn;   /* Non-zero if the cursor is on the bar's line. */
static double bar_last; /* Time at which the bar was last drawn. */

/* The line for each item updated is printed in two parts: the start,
 * naming the item, then the result once the item is done.  Anything
 * else printed in between, such as a warning or a prompt, goes on a
 * line of its own, and the start is printed again before the
 * result. */
static char *line_label; /* Start of the line for the item, or NULL. */
static int line_open;    /* Non-zero if line_label ends the output. */

static double bar_time(void)
{
    struct timeval tv;

    gettimeofday(&tv, NULL);
    return tv.tv_sec + tv.tv_usec / 1000000.0;
}

/* Returns the width of the terminal in columns. */
static int bar_columns(void)
{
    const char *env = getenv("COLUMNS");
#ifdef TIOCGWINSZ
    struct winsize ws;

    if (ioctl(STDOUT_FILENO, TIOCGWINSZ, &ws) == 0 && ws.ws_col > 0)
        return ws.ws_col;
#endif

    if (env) {
        char *end;
        long cols;

        errno = 0;
        cols = strtol(env, &end, 10);
        if (errno == 0 && end != env && *end == '\0'
            && cols > 0 && cols <= INT_MAX)
            return (int)cols;
    }

    return 80;
}

/* Returns the length in bytes of the character at the start of str,
 * and sets *width to the number of columns of the terminal which it
 * uses. */
static size_t bar_char(const char *str, int *width)
{
    mbstate_t state;
    wchar_t wc;
    size_t ret;

    memset(&state, 0, sizeof state);
    ret = mbrtowc(&wc, str, strlen(str), &state);
    *width = 1;
    if (ret == 0 || ret == (size_t)-1 || ret == (size_t)-2) {
        /* Not valid in this locale; take it as a single byte. */
        return 1;
    }
    if (wcwidth(wc) >= 0)
        *width = wcwidth(wc);

    return ret;
}

/* Returns the longest tail of str which fits in max columns of the
 * terminal, and sets *cols to the number of columns which the whole
 * of str uses. */
static const char *bar_tail(const char *str, int max, int *cols)
{
    const char *p;
    int width, excess;

    *cols = 0;
    p = str;
    while (*p) {
        p += bar_char(p, &width);
        *cols += width;
    }

    excess = *cols - max;
    p = str;
    while (*p && excess > 0) {
        p += bar_char(p, &width);
        excess -= width;
    }

    return p;
}

/* Returns a copy of str, to be freed with ne_free, in which each
 * control character, such as a newline or tab in the name of a file,
 * is replaced by "?", so that it cannot move the cursor. */
static char *bar_visible(const char *str)
{
    char *ret = ne_strdup(str), *p;

    for (p = ret; *p; p++) {
        if ((unsigned char)*p < 0x20 || *p == 0x7f)
            *p = '?';
    }

    return ret;
}

/* Draw the line for the transfer in progress, of which num bytes of
 * total are complete: the label, the bar if there is room, then the
 * percentage complete.  Only the label is drawn if the total is not
 * known. */
static void bar_draw(ne_off_t num, ne_off_t total)
{
    ne_buffer *buf = ne_buffer_create();
    /* The last column is left empty, so that the terminal never
     * wraps the line. */
    int avail = bar_columns() - 1, cols, n, width = 0;
    char percent[16] = "", *label = bar_visible(bar_label);
    const char *tail;

    if (total > 0) {
        ne_snprintf(percent, sizeof percent, " %3d%%",
                    num < total ? (int)(100.0 * num / total) : 100);
        bar_tail(label, avail, &cols);
        /* The bar is left out if there is no room for it. */
        if (avail - BAR_WIDTH - 2 - (int)strlen(percent)
            >= (cols < BAR_LABEL_MIN ? cols : BAR_LABEL_MIN))
            width = BAR_WIDTH;
    }

    avail -= (width ? width + 2 : 0) + (int)strlen(percent);
    if (avail < 0)
        avail = 0;

    ne_buffer_czappend(buf, "\r");
    /* A label which is too long loses its start, since the name of
     * the file is at the end. */
    tail = bar_tail(label, avail, &cols);
    if (tail != label) {
        tail = bar_tail(label, avail > 3 ? avail - 3 : 0, &cols);
        if (avail >= 3)
            ne_buffer_czappend(buf, "...");
    }
    ne_buffer_zappend(buf, tail);

    if (width) {
        int filled = num < total ? (int)((double)num / total * width) : width;

        ne_buffer_concat(buf, bar_utf8 ? "" : "[",
                         bar_colour ? "\033[32m" : "", NULL);
        for (n = 0; n < width; n++) {
            if (n == filled && bar_colour)
                ne_buffer_czappend(buf, "\033[90m");
            if (n < filled)
                ne_buffer_zappend(buf, bar_utf8 ? "▰" : "=");
            else if (bar_utf8)
                ne_buffer_czappend(buf, "▱");
            else
                ne_buffer_zappend(buf, n == filled ? ">" : " ");
        }
        ne_buffer_concat(buf, bar_colour ? "\033[0m" : "",
                         bar_utf8 ? "" : "]", NULL);
    }

    /* Erase whatever is left of the line as last drawn. */
    ne_buffer_concat(buf, percent, "\033[K", NULL);
    fwrite(buf->data, 1, ne_buffer_size(buf), stdout);
    fflush(stdout);
    ne_buffer_destroy(buf);
    ne_free(label);
    bar_drawn = 1;
}

static void line_set(const char *format, va_list ap)
    ne_attribute((format(printf, 1, 0)));

/* Set the start of the line for an item from the printf-style format
 * and arguments, without printing it. */
static void line_set(const char *format, va_list ap)
{
    va_list aq;
    int len;

    if (line_label)
        ne_free(line_label);
    va_copy(aq, ap);
    len = vsnprintf(NULL, 0, format, aq);
    va_end(aq);
    line_label = ne_malloc(len > 0 ? len + 1 : 1);
    if (len > 0)
        vsnprintf(line_label, len + 1, format, ap);
    else
        line_label[0] = '\0';
    bar_label = NULL;
    line_open = bar_drawn = 0;
}

/* Print the start of the line for the item, unless it ends the output
 * already. */
static void line_resume(void)
{
    if (line_label && !line_open) {
        fputs(line_label, stdout);
        fflush(stdout);
        line_open = 1;
    }
}

static void line_start(const char *format, ...)
    ne_attribute((format(printf, 1, 2)));

/* Begin the line for an item, given by the printf-style format and
 * arguments. */
static void line_start(const char *format, ...)
{
    va_list ap;

    va_start(ap, format);
    line_set(format, ap);
    va_end(ap);
    line_resume();
}

/* Called before printing anything other than the line for an item.
 * A bar is erased, and is drawn again by the next update; otherwise
 * the unfinished line is ended. */
static void line_break(void)
{
    if (bar_label) {
        if (bar_drawn)
            fputs("\r\033[K", stdout);
        bar_drawn = 0;
        bar_last = 0.0;
    }
    else if (line_open)
        putchar('\n');
    line_open = 0;
}

/* Forget the line for the item, which has been finished. */
static void line_end(void)
{
    if (line_label)
        ne_free(line_label);
    line_label = bar_label = NULL;
    line_open = bar_drawn = 0;
}

static void line_finish(const char *format, ...)
    ne_attribute((format(printf, 1, 2)));

/* End the line for an item with the result, given by the printf-style
 * format and arguments. */
static void line_finish(const char *format, ...)
{
    va_list ap;

    line_resume();
    va_start(ap, format);
    vprintf(format, ap);
    va_end(ap);
    line_end();
}

static void bar_start(const char *format, ...)
    ne_attribute((format(printf, 1, 2)));

/* Begin the line for the transfer of a file.  The printf-style
 * format and arguments give the label for the file, ending with the
 * "[" which opens the row of dots. */
static void bar_start(const char *format, ...)
{
    va_list ap;
    size_t len;

    if (bar_usable == -1) {
        const char *term = getenv("TERM"), *no_colour = getenv("NO_COLOR");

        bar_usable = isatty(STDOUT_FILENO) && term
            && strcmp(term, "dumb") != 0;
        bar_colour = no_colour == NULL || no_colour[0] == '\0';
#ifdef HAVE_NL_LANGINFO
        bar_utf8 = strcmp(nl_langinfo(CODESET), "UTF-8") == 0;
#endif
    }

    va_start(ap, format);
    line_set(format, ap);
    va_end(ap);
    if (bar_usable && bar_columns() >= BAR_MIN_COLUMNS) {
        len = strlen(line_label);
        if (len && line_label[len - 1] == '[')
            line_label[len - 1] = '\0';
        bar_label = line_label;
        bar_last = 0.0;
        bar_draw(0, -1);
    }
    else
        line_resume();
}

static void bar_finish(const char *dots_format, const char *format, ...)
    ne_attribute((format(printf, 2, 3)));

/* End the line for a transfer with the result, given by the
 * printf-style format and arguments.  If a bar was being drawn it is
 * erased, to leave the label and the result.  If dots were used,
 * dots_format is used in place of format: it takes the same
 * arguments, and begins with the "]" which closes the row of dots. */
static void bar_finish(const char *dots_format, const char *format, ...)
{
    va_list ap;

    if (bar_label) {
        /* The label is printed in full, even if it is too long for
         * the line, since the line is not redrawn again. */
        printf("%s%s", bar_drawn ? "\r\033[K" : "", bar_label);
    }
    else {
        line_resume();
        format = dots_format;
    }

    va_start(ap, format);
    vprintf(format, ap);
    va_end(ap);
    line_end();
}

int main(int argc, char *argv[])
{
    int ret = 0, numgoodsites;
    struct site *current;

#ifdef HAVE_SETLOCALE
    setlocale(LC_ALL, "");
#endif

#ifdef ENABLE_NLS
    bindtextdomain(PACKAGE_NAME, LOCALEDIR);
    textdomain(PACKAGE_NAME);
#endif /* ENABLE_NLS */

    fe_initialize();
    init(argc, argv);

    if (numsites == 0 && action == action_view)
	allsites = 1;

    if (!allsites) {
	/* Mark all the sites we are interested in */
	int num;
	for (num=0; num < numsites; num++) {
	    current = site_find(sitenames[num]);
	    if (current == NULL) {
		printf(
		    _("%s: Error: No site called `%s' found - skipping.\n"), 
		    progname, sitenames[num]);
	    } else {
		current->use_this = true;
	    }
	}
    }    

    /* Count the number of sites that are okay. */
    numgoodsites = verify_sites(all_sites, action);

    /* Handle the dump sites request */
    if (action == action_view) {
	return list_site_definitions(all_sites);
    }
    
    if (numgoodsites==0) {
	if (numsites > 0) {
	    printf(_("%s: No valid sites specified.\n"), progname);
	} else {
	    printf(_("%s: No sites specified.\n"), progname);
	}
	printf(_("Try `%s --help' for more information.\n"), progname);
	exit(-1);
    }

    for (current=all_sites; current!=NULL; current=current->next) {
	
	if (current->use_this || allsites) {
	    if (!listflat && quiet == 0) {
		print_banner(current, action);
	    }
	    ret = act_on_site(current, action);
	    /* Released already if the stored state was written. */
	    site_unlock_storage(current);
	}

    }
    
    return ret;
}

/* Display the line introducing the action on SITE, giving its URL
 * where it has one. */
static void print_banner(struct site *site, enum action act)
{
    const char *doing = _(actions[act].doing);
    char *url = site_url(site);

    if (url) {
        printf(_("%s: %c%s site `%s' (%s)\n"), progname, toupper(*doing),
               doing + 1, site->name, url);
        ne_free(url);
    }
    else {
        printf(_("%s: %c%s site `%s' (on %s in %s)\n"), progname,
               toupper(*doing), doing + 1, site->name,
               site->server.hostname, site->remote_root_user);
    }
}

/* Produce the normal listing output for the given site.
 */
static void list_site_changes(struct site *the_site)
{
    struct site_file *current;
    int count;

    if (the_site->numnew > 0) {
	printf(_("* These items have been added since the last update:\n"));
	count = 0;
	for (current = the_site->files; current!=NULL; current=current->next) {
	    if (current->diff == file_new) {
		if (count++) printf(", ");
		if (current->type == file_dir) printf(_("dir:"));
		printf("%s", file_name(current));
	    }
	}
	putchar('\n');
    }
    if ((the_site->numchanged > 0) || (the_site->numignored > 0)) {
	printf(_("* These items have been changed since the last update:\n"));
	if (the_site->numignored > 0) {
	    printf(_("  Changes to items in [brackets] are ignored during updates.\n"));
	}    
	count = 0;
	for (current = the_site->files; current!=NULL; current=current->next) {
	    if (current->diff == file_changed) {
		if (count++) printf(", ");
		printf("%s%s%s", current->ignore?"[":"", file_name(current),
			current->ignore?"]":"");
	    }
	}
	putchar('\n');
    }
    if (the_site->numdeleted > 0) {
	if (the_site->nodelete) {
	    printf(_("* These items have been deleted, but will be left on the server:\n"));
	} else {
	    printf(_("* These items have been deleted since the last update:\n"));
	}
	count = 0;
	for (current = the_site->files; current!=NULL; current=current->next) {
	    if (current->diff == file_deleted) {
		if (count++) printf(", ");
		if (current->type == file_dir) printf(_("dir:"));
		printf("%s", file_name(current));
	    }
	}
	putchar('\n');
    }
    if (the_site->nummoved > 0) {
	printf(_("* These items have been moved since the last update:\n"));
	count = 0;
	for (current = the_site->files; current!=NULL; current=current->next) {
	    if (current->diff == file_moved) {
		/* TODO: move to directory */
		if (count++) printf(", ");
		printf("%s->%s", current->stored.filename, 
			current->local.filename);
	    }
	}
	putchar('\n');
    }
}

static const char *get_perms_mode(struct site *site)
{
    switch (site->perms) {
    case sitep_ignore:
	return _("Ignored");
    case sitep_exec:
	return _("Maintained for executables");
    default:
	return _("Always maintained");
    }
}

static const char *get_symlinks_mode(struct site *site)
{
    switch (site->symlinks) {
    case sitesym_ignore:
	return _("Ignored");
    case sitesym_maintain:
	return _("Maintained");
    default:
	return _("Followed");
    }
}

static int list_site_definitions(struct site *sites)
{
    struct site *current;
    for (current = sites; current != NULL; current = current->next) {
        /* FIXME: Possibly, make sure we have the actual port number first
         * so we don't have to mess around printing out the port */
        if (!current->use_this && !allsites) continue;
        printf(_("Site: %s\n\tServer: %s"), current->name,
                current->server.hostname);
        printf(_("  Port: "));
        if (current->server.port == 0) {
            printf(_("(default)\n"));
        }
        else {
            printf(_("%d\n"), current->server.port);
        }
        printf(_("\tProtocol: %s    Username: %s\n"),
                site_get_protoname(current),
                current->server.username?current->server.username:
                _("(unspecified)"));
        if (! current->ftp_pasv_mode)
            printf(_("\tPassive mode FTP will not be used.\n"));
        if (current->ftp_secure)
            printf(_("\tFTP over TLS will be used.\n"));
        printf(_("\tRemote directory: %s\n\tLocal directory: %s\n"),
                current->remote_root_user, current->local_root_user);
        printf(_("\tPermissions: %s     Symlinks: %s\n"),
                get_perms_mode(current), get_symlinks_mode(current));
        if (current->nodelete)
            printf(_("\tRemote files will not be deleted.\n"));
        if (current->checkmoved)
            printf(_("\tFiles will be moved remotely if moved locally.\n"));
    }
    return 0;
}

/* Called to ensure only one action is specified at once */
static void set_action(enum action newact)
{
    if (action != action_none) {
	printf(_("%s: Error: Only specify ONE operation mode at a time.\n"),
		progname);
	printf(_("Try `%s --help' for more information.\n"), progname);
	exit(-1);
    } else {
	action = newact;
    }
}

static void parse_cmdline(int argc, char *argv[])
{
    int optc;
    int firstlist = false;
    static const char *shortopts =
#ifdef NE_DEBUGGING
        "d:g:"
#endif
        "acefhiklonp:qr:suvVyZ"; /* available: bgjmntwx */
    static const struct option longopts[] = {
        /* Operation modes */
        { "update", no_argument, NULL, 'u' },
        { "verify", no_argument, NULL, 'e' },
        { "initialize", no_argument, NULL, 'i' },
        { "fetch", no_argument, NULL, 'f' },
        { "synchronize", no_argument, NULL, 's' },
        { "list", no_argument, NULL, 'l' },
        { "flatlist", no_argument, NULL, 'Z' },
        { "keep-going", no_argument, NULL, 'k' },
        { "dry-run", no_argument, NULL, 'n' },
        { "show-progress", no_argument, NULL, 'o' },
/*      { "force-overwrite", no_argument, NULL, 't' }, */
        { "help", no_argument, NULL, 'h' },
        { "catchup", no_argument, NULL, 'c' },
        { "view", no_argument, NULL, 'v' },
        /* Options */
        { "quiet", no_argument, &quiet, 1 },
        { "silent", no_argument, &quiet, 2 },
        { "rcfile", required_argument, NULL, 'r' },
        { "storepath", required_argument, NULL, 'p' },
#ifdef NE_DEBUGGING
        { "debug", required_argument, NULL, 'd' },
        { "logfile", required_argument, NULL, 'g' },
#endif
        { "prompting", no_argument, NULL, 'y' },
        { "allsites", no_argument, NULL, 'a' },
        { "version", no_argument, NULL, 'V' },
        { 0, 0, 0, 0 }
    };

#ifdef NE_DEBUGGING
    /* Debugging defaults to off and stderr */
    int use_debug_mask = 0;
    FILE *use_debug_stream = stderr;
#endif

    /* Defaults */
    allsites = prompting = false;
    show_progress = false;
    action = action_none;
    progname = base_name(argv[0]);

    /* Read the cmdline args */
    while ((optc = getopt_long(argc, argv,
                               shortopts, longopts, NULL)) != -1) {
        switch (optc) {
        case 0:
            /* Make the action list mode if they gave --flatlist */
            if (listflat == true)
                action = action_list;
            break;
        case 'Z':
            listflat = true;
            set_action(action_list);
            break;
        case 'l':
            if (firstlist == false) {
                set_action(action_list);
                firstlist = true;
            }
            else {
                listflat = true;
            }
            break;
        case 's': set_action(action_synch); break;
        case 'e': set_action(action_verify); break;
        case 'f': set_action(action_fetch); break;
        case 'i': set_action(action_init); break;
        case 'c': set_action(action_catchup); break;
        case 'u': set_action(action_update); break;
        case 'v':
            set_action(action_view);
            break;
        case 'q': quiet++; break;
        case 'r':
            if (strlen(optarg) != 0) {
                rcfile = ne_strdup(optarg);
            }
            else {
                usage();
                exit(-1);
            }
            break;
        case 'p':
            if (optarg[0] == '\0') {
                usage();
                exit(-1);
            }
            if (optarg[strlen(optarg) - 1] != '/')
                copypath = ne_concat(optarg, "/", NULL);
            else
                copypath = ne_strdup(optarg);
            break;
#ifdef NE_DEBUGGING
        case 'd': {
            char errbuf[20];
            /* set debugging level */

            if (map_debug_options(optarg, &use_debug_mask, errbuf)) {
                printf(_("%s: Error: Debug channel %s not known.\n"),
                       progname, errbuf );
                exit(-1);
            }
        } break;
        case 'g': {
            FILE *f = fopen(optarg, "a+");
            if (f == NULL) {
                printf(_("%s: Warning: Could not open `%s' to use as logfile.\n"),
                       progname, optarg);
                f = stderr;
            }
            else {
                use_debug_stream = f;
                /* TODO: Close this stream when we exit?... welll...
                 * we *could* do. */
            }
        } break;
#endif
        case 'y':
            prompting = true;
            break;
        case 'k':
            keepgoing = true;
            break;
        case 'a':
            allsites = true;
            break;
        case 'n':
            dry_run = true;
            break;
        case 'o':
            show_progress = true;
            break;
        case 'V':
            version();
            puts(ne_version_string());
            exit(0);
        case 'h': usage(); exit(0);
        case '?':
        default:
            printf(_("Try `%s --help' for more information.\n"), progname);
            exit(1);
        }
    }

    /* Set the default action mode */
    if (action == action_none)
        action = action_list;

    /* Dry-run mode is only currently supported for --update */
    if (dry_run && action != action_update) {
        printf(_("%s: Error: Dry run mode is currently only supported "
                 "for updates.\n"),
               progname);
        exit(1);
    }

#ifdef NE_DEBUGGING
    ne_debug_init(use_debug_stream, use_debug_mask);
#else
    ne_debug_init(stderr, 0);
#endif

    /* Get those site names off the end of the cmdline */
    for (numsites = 0 ; optind < argc; optind++) {
        sitenames[numsites++] = argv[optind];
        if (numsites == MAXSITES) {
            printf(_("%s: Warning: Only %d sites can be specified on the command line!\nExtra entries are being skipped.\n"), progname, MAXSITES);
            break;
        }
    }

}

static int get_username(const char *prompt, char *buffer)
{
    printf("%s", prompt);
    fflush(stdout);
    if (fgets(buffer, FE_LBUFSIZ, stdin)) {
	ne_shave(buffer, "\r\n ");
	return 0;
    } else {
	return -1;
    }
}

int fe_accept_cert(const ne_ssl_certificate *cert, int failures)
{
    const char *id = ne_ssl_cert_identity(cert);
    char *dn, fprint[61];

    ne_ssl_cert_digest(cert, fprint);

    line_break();
    puts(_("WARNING: Server certificate is not trusted."));

    if (id)
        printf(_("Certificate was issued for server `%s'.\n"), id);
    else
        puts(_("WARNING: Certificate does not specify a server"));

    printf(_("Fingerprint: %s\n"), fprint);

    dn = ne_ssl_readable_dname(ne_ssl_cert_subject(cert));
    printf(_("Issued to: %s\n"), dn);
    ne_free(dn);

    dn = ne_ssl_readable_dname(ne_ssl_cert_issuer(cert));
    printf(_("Issued by: %s\n"), dn);
    ne_free(dn);

    printf(_("Do you wish to accept this certificate? (y/n) "));
    fflush(stdout);

    return !yesno();
}

/* Run the given shell command, storing the first line it prints in
 * password, a buffer of size FE_LBUFSIZ.  Returns password, or NULL if
 * the command failed. */
static char *run_password_command(const char *command, char *password)
{
    FILE *fp;

    fflush(stdout);
    fp = popen(command, "r");
    if (fp == NULL)
        return NULL;

    if (fgets(password, FE_LBUFSIZ, fp) == NULL)
        password[0] = '\0';
    password[strcspn(password, "\r\n")] = '\0';

    /* Discard any more output, so that the command isn't killed by
     * SIGPIPE when writing it. */
    while (fgetc(fp) != EOF)
        ;

    return pclose(fp) == 0 ? password : NULL;
}

int fe_login(fe_login_context ctx, const char *realm,
             const struct site_host *host, char *username, char *password)
{
    const char *server =
        ctx == fe_login_server ? N_("server") : N_("proxy server");
    char *tmp;

    if (interrupted)
        return -1;

    line_break();

    if (host->password_command && username[0] != '\0') {
        /* Nothing to prompt for. */
    }
    else if (realm) {
        printf(_("Authentication required for %s on %s `%s':\n"),
               realm, server, host->hostname);
    }
    else {
        printf(_("Authentication required on %s `%s':\n"), server,
               host->hostname);
    }

    if (username[0] == '\0') {
        if (get_username(_("Username: "), username) || interrupted) {
            printf(_("\nAuthentication aborted!\n"));
            return -1;
        }
    }
    else if (host->password_command == NULL) {
        printf(_("Username: %s\n"), username);
    }

    /* An empty password aborts: glibc's getpass() returns an empty
     * string, not NULL, at end of input and if the read is
     * interrupted by Ctrl-C, so this also catches those. */
    if (host->password_command)
        tmp = run_password_command(host->password_command, password);
    else
        tmp = getpass(_("Password: "));
    if (tmp == NULL || tmp[0] == '\0' || interrupted) {
        printf(_("Authentication aborted!\n"));
        return -1;
    }

    if (tmp != password)
        ne_strnzcpy(password, tmp, FE_LBUFSIZ);

    if (in_transfer)
        upload_sofar = 0;
    return 0;
}

int fe_decrypt_clicert(const ne_ssl_client_cert *cert, char *password)
{
    const char *name = ne_ssl_clicert_name(cert);
    char *tmp;

    line_break();
    printf(_("%s: Encrypted client certificate configured%s%s.\n"),
           progname, name ? ": " : "", name ? name : "");

    tmp = getpass(_("Password: "));
    if (tmp == NULL) {
        return -1;
    }

    ne_strnzcpy(password, tmp, FE_LBUFSIZ);
    return 0;
}

void fe_warning(const char *descr, const char *reason, const char *err)
{
    line_break();
    printf("%s: Warning", progname);
    if (reason != NULL)
        printf(" on `%s':\n", reason);
    else
        printf(":\n");
    printf("%s", descr);
    if (err != NULL)
        printf(" - %s\n", err);
    else
        printf("\n");
}

static void interrupt_handler(int signo)
{
    interrupted = 1;
}

/* Arrange for SIGINT and SIGTERM to stop the operation rather than
 * killing sitecopy, so that the stored state is written and the
 * storage file unlocked. */
static void catch_interrupts(void)
{
#ifdef HAVE_SIGACTION
    struct sigaction sa;

    memset(&sa, 0, sizeof sa);
    sa.sa_handler = interrupt_handler;
    sigemptyset(&sa.sa_mask);
    /* Deliberately not SA_RESTART: a blocking read in progress then
     * fails with EINTR rather than being restarted. */
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
#else
    signal(SIGINT, interrupt_handler);
    signal(SIGTERM, interrupt_handler);
#endif
}

int fe_interrupted(void)
{
    return interrupted;
}

int fe_can_update(const struct site_file *file)
{
    char tmp[256];

    if (interrupted) return false;
    if (!prompting) return true;

    switch (file->type) {
    case file_dir:
	if (file->diff == file_new) {
	    printf(_("Create %s/"), file_name(file));
	} else {
	    printf(_("Delete %s/"), file_name(file));
	}
	break;
    case file_file:
	switch (file->diff) {
	case file_changed:
	case file_new: 
            ne_snprintf(tmp, sizeof tmp, "%" NE_FMT_OFF_T, file->local.size);
	    printf(_("Upload %s (%s bytes)"), file_name(file), tmp);
            break;
	case file_deleted: printf(_("Delete %s"), file_name(file)); break;
	case file_moved: printf(_("Move %s->%s"), file->stored.filename,
				 file_name(file)); break;
	default:
	    assert(0);
	    break;
	}
	break;
    case file_link:
	switch (file->diff) {
	case file_changed: printf(_("Change %s"), file_name(file)); break;
	case file_new: printf(_("Create %s"), file_name(file)); break;
	case file_deleted: printf(_("Remove %s"), file_name(file)); break;
	default:
	    assert(0);
	    break;
	}
	break;
    }
    printf(_("? (y/n) "));
    fflush(stdout);
    return yesno();
}

void fe_checksumming(const char *filename)
{
    switch (quiet) {
    case 0:
        in_transfer = 0;
        line_start(_("Checksumming %s: ["), filename);
        break;
    case 1:
        printf("%s\n", filename);
        break;
    default:
        break;
    }
}

void fe_checksummed(const char *file, int success, const char *err)
{
    if (quiet == 0) {
        if (success)
            line_finish(_("] done.\n"));
        else
            line_finish(_("] failed:\n%s\n"), err);
    }
}

void fe_setting_perms(const struct site_file *file)
{
    if (quiet == 0) {
        line_start(_("Setting permissions on %s%s: "), file_name(file),
                   file->type == file_dir ? "/" : "");
    }
}

void fe_set_perms(const struct site_file *file, int success,
                  const char *error)
{
    if (quiet == 0) {
        if (success)
            line_finish(_("done.\n"));
        else
            line_finish(_("failed:\n%s\n"), error);
    }
}

/* Called when the given files is about to be updated */
void fe_updating(const struct site_file *file)
{
    if (quiet) {
        if (quiet == 1) {
            printf("%s\n", file_name(file));
        }
        return;
    }

    in_transfer = 0;
    switch (file->type) {
    case file_dir:
        if (file->diff == file_new) {
            line_start(_("Creating %s/: "), file_name(file));
        }
        else {
            line_start(_("Deleting %s/: "), file_name(file));
        }
        break;
    case file_file:
        switch (file->diff) {
        case file_changed:
        case file_new:
            bar_start(_("Uploading %s: ["), file_name(file));
            break;
        case file_deleted:
            line_start(_("Deleting %s: "), file_name(file));
            break;
        case file_moved:
            line_start(_("Moving %s->%s: "), file->stored.filename,
                       file->local.filename);
            break;
        default:
            assert(0);
            break;
        }
        break;
    case file_link:
        switch (file->diff) {
        case file_changed:
            line_start(_("Changing %s: "), file_name(file));
            break;
        case file_new:
            line_start(_("Creating %s: "), file_name(file));
            break;
        case file_deleted:
            line_start(_("Deleting %s: "), file_name(file));
            break;
        default:
            assert(0);
        }
        break;
    }

}

void fe_updated(const struct site_file *file, int success, const char *error)
{
    char wrap = error && strlen(error) < 30 ? ' ' : '\n';

    /* Progress must stay in step with upload_total, which counts only
     * changed and new files; moves, deletions and the pre-upload
     * delete of nooverwrite mode must not advance the counter. */
    if (file->diff == file_changed || file->diff == file_new) {
        upload_sofar += file->local.size;
    }

    if (quiet > 0) {
        if (! success) {
            printf(_("Failed to update %s:%c%s\n"), file_name(file), wrap, error);
        }
        return;
    }
    if (file->type == file_dir
        || (file->diff != file_changed && file->diff != file_new)) {
        if (success) {
            line_finish(_("done.\n"));
        }
        else {
            line_finish(_("failed:%c%s\n"), wrap, error);
        }
    }
    else {
        if (success) {
            if (show_progress) {
                double prog = (100 * (double)upload_sofar) / (double)upload_total;
                if (upload_total == 0) prog = 0;
                bar_finish("] done. (%.0f%% finished)\n",
                           "done. (%.0f%% finished)\n", prog);
            }
            else {
                bar_finish(_("] done.\n"), _("done.\n"));
            }
        }
        else {
            bar_finish(_("] failed:%c%s\n"), _("failed:%c%s\n"),
                       wrap, error);
        }
    }
}

void fe_synching(const struct site_file *file)
{
    if (quiet) {
        printf("%s\n", file_name(file));
        return;
    }

    in_transfer = 0;
    switch (file->type) {
    case file_dir:
        if (file->diff != file_new) {
            line_start(_("Creating %s/: "), file_name(file));
        }
        else {
            line_start(_("Deleting %s/: "), file_name(file));
        }
        break;
    case file_file:
        switch (file->diff) {
        case file_changed:
        case file_deleted:
            bar_start(_("Downloading %s: ["), file_name(file));
            break;
        case file_new:
            line_start(_("Deleting %s: "), file_name(file));
            break;
        case file_moved:
            line_start(_("Moving %s->%s: "), file->local.filename,
                       file->stored.filename);
            break;
        default:
            break;
        }
        break;
    case file_link:
        /* TODO-ng */
        break;
    }
}

void fe_synched(const struct site_file *file, int success, const char *error)
{
    if (quiet)
        return;

    if (file->type == file_dir
        || (file->diff != file_changed && file->diff != file_deleted)) {
        if (success) {
            line_finish(_("done.\n"));
        }
        else {
            line_finish(_("failed:\n%s\n"), error);
        }
    }
    else {
        if (success) {
            bar_finish(_("] done.\n"), _("done.\n"));
        }
        else {
            bar_finish(_("] failed:\n%s\n"), _("failed:\n%s\n"), error);
        }
    }
}

void fe_verified(const char *name, enum file_diff match)
{
    const char *state = "huh?";
    switch (match) {
    case file_changed:
	state = _("Changed on server");
	break;
    case file_new:
	state = _("Added on server");
	break;
    case file_unchanged:
    case file_deleted:
    case file_moved:
	return;
	break;
    }
    printf(_("%s: %s\n"), state, name);
}

void fe_transfer_progress(ne_off_t num, ne_off_t total)
{
    if (quiet == 0) {
        if (bar_label) {
            double now = bar_time();

            /* Redraw the bar at most ten times a second. */
            if (now - bar_last >= 0.1 || now < bar_last) {
                bar_draw(num, total);
                bar_last = now;
            }
        }
        else {
            line_resume();
            putchar('.');
            fflush(stdout);
        }
        in_transfer = 1;
    }
}

void fe_connection(fe_status status, const char *info) {}

void fe_fetch_found(const struct site_file *file) 
{
    char tmp[80];

    switch (file->type)  {
    case file_dir:
	printf(_("Directory: %s/\n"), file->stored.filename);
	break;
    case file_file:
	/* TODO: could put checksum or modtime in here as appropriate */
        ne_snprintf(tmp, sizeof tmp, "%" NE_FMT_OFF_T, file->stored.size);
	printf(_("File: %s - size %s%s\n"), 
	       file->stored.filename, tmp, 
	       file->stored.ascii?_(" (ASCII)"):"");
	break;
    case file_link:
	printf(_("Link: %s - target %s\n"), file->stored.filename,
	       file->stored.linktarget);
	break;
    }
}

static void init_sites(void)
{
    int ret;
    
    /* Read the rcfile */
    ret = rcfile_read(&all_sites);
    if (ret == RC_OPENFILE) {
	printf(_("%s: Error: Could not open rcfile: %s.\n"),
		progname, rcfile);
	exit(-1);
    } else if (ret == RC_CORRUPT) {
	printf(_("%s: rcfile corrupt at line %d:\n%s\n"),
		progname, rcfile_linenum, rcfile_err);
	exit(-1);
    }
}

/* Verify sites list. */
static int verify_sites(struct site *sites, enum action act)
{
    int count = 0, ret;
    struct site *current;
    int isokay;

    for (current = sites; current != NULL; current = current->next) {
        if (!current->use_this && !allsites) continue;
        /* Check the site rcfile entry is okay */
        ret = rcfile_verify(current);
        switch (ret) {
        case SITE_ACCESSLOCALDIR:
            printf(_("%s: Could not read directory for `%s':\n\t%s\n"),
                    progname, current->name, current->local_root);
            break;
        case SITE_NOSERVER:
            printf(_("%s: Server not specified in site `%s'.\n"),
                    progname, current->name);
            break;
        case SITE_NOREMOTEDIR:
            printf(_("%s: Remote directory not specified in site `%s'.\n"),
                    progname, current->name);
            break;
        case SITE_NOLOCALDIR:
            printf(_("%s: Local directory not specified in site `%s'.\n"),
                    progname, current->name);
            break;
        case SITE_INVALIDPORT:
            printf(_("%s: Invalid port used in site `%s'.\n"),
                    progname, current->name);
            break;
        case SITE_NOMAINTAIN:
            printf(_("%s: %s cannot maintain symbolic links (site `%s').\n"),
                    progname, site_get_protoname(current), current->name);
            break;
        case SITE_NOREMOTEREL:
            printf(_("%s: Cannot use a relative remote directory in %s (site `%s').\n"), progname, site_get_protoname(current), current->name);
            break;
        case SITE_NOPERMS:
            printf(_("%s: File permissions are not supported in %s (site `%s').\n"), progname, site_get_protoname(current), current->name);
            break;
        case SITE_NOSAFEOVER:
            printf(_("%s: Safe mode cannot be used in conjunction with nooverwrite (site `%s').\n"), progname, current->name);
            break;
        case SITE_NOSAFETEMPUP:
            printf(_("%s: Safe mode cannot be used in conjunction with tempupload (site `%s').\n"), progname, current->name);
            break;
        case SITE_NORENAMES:
            printf(_("%s: Can only check for renamed files when checksumming (site `%s').\n"), progname, current->name);
            break;
        case SITE_NOFTPSSL:
            printf(_("%s: FTP over TLS requires sitecopy built with neon "
                     "0.37 or later with SSL support (site `%s').\n"),
                   progname, current->name);
            break;
        case SITE_UNSUPPORTED:
            printf(_("%s: The protocol `%s' is unsupported (site `%s').\n"),
                    progname, current->proto_string, current->name);
            break;
        case 0:
            /* Success */
            break;
        default:
            printf(_("%s: Unhandled error %d in site `%s' - please contact the maintainer.\n"), progname, ret, current->name);
            break;
        }

        if (ret != 0) {
            isokay = false;
        }
        else {
            isokay = true;
        }

        if (isokay && (actions[act].flags & A_WRITES)) {
            /* Hold the lock over reading the stored state and writing
             * it back, so that two processes cannot each update the
             * site and lose the other's record of what it did. */
            ret = site_lock_storage(current);
            if (ret != SITE_OK) {
                printf(_("%s: Error: Could not lock storage file for `%s':\n"
                         "%s: Error: %s\n"),
                       progname, current->name, progname, current->last_error);
                isokay = false;
            }
        }

        if (isokay && (actions[act].flags & A_LOCAL)) {
            site_read_local_state(current);
        }

        if (isokay && (actions[act].flags & A_STORED)) {
            ret = site_read_stored_state(current);
            switch (ret) {
            case SITE_ERRORS:
                printf(_("%s: Error: Corrupt site storage file for `%s':\n%s: %s\n"),
                        progname, current->name, progname, current->last_error);
                isokay = false;
                break;
            case SITE_FAILED:
                if ((actions[act].flags & A_COND_STORED) == A_COND_STORED) {
                    break;
                }
                else {
                    printf(_(
                        "%s: Error: No storage file for `%s'.\n"
                        "%s: Use --init, --catchup or --fetch to create a storage file.\n"),
                           progname, current->name, progname);
                }
                isokay = false;
            default:
                break;
            }
        }

        if (isokay) {
            count++;
        }
        else {
            printf(_("%s: Skipping site `%s'.\n"), progname, current->name);
            current->use_this = false;
            site_unlock_storage(current);
        }

    }
    return count;
}

/* Write the stored state of the site, reporting a failure to do so.
 * Returns zero on success, or non-zero if it could not be written. */
static int write_stored_state(struct site *site)
{
    if (site_write_stored_state(site) == SITE_OK)
        return 0;

    printf(_("%s: Error: Could not write storage file for site `%s' (%s):\n"
             "%s: Error: %s\n"
             "%s: Error: The changes made have not been recorded.\n"),
           progname, site->name, site->infofile,
           progname, site->last_error, progname);

    return -1;
}

static int issue_error(struct site *site, enum action actno, int error) 
{
    struct action_info *act = &actions[actno];
    int ret;
    switch (error) {
    case SITE_OK:
	if (quiet == 0) {
	    printf(_("%s: %s completed successfully.\n"), progname, 
		   _(act->verb));
	}
	ret = 0;
	break;
    case SITE_UNSUPPORTED:
	printf(_("%s: %s unsupported for %s.\n"), progname, _(act->verb), 
		site_get_protoname(site));
	ret = 4;
	break;
    case SITE_ERRORS:
	printf(_("%s: Errors occurred while %s the %s site.\n"), progname,
		_(act->doing), _(act->subject));
	ret = 1;
	break;
    case SITE_INTERRUPTED:
	/* The line in progress, e.g. a prompt, is left unfinished. */
	putchar('\n');
	printf(_("%s: Interrupted while %s the %s site `%s'.\n"),
	       progname, _(act->doing), _(act->subject), site->name);
	ret = 3;
	break;
    case SITE_LOOKUP:
	printf(_("%s: Error: Could not resolve remote hostname (%s).\n"),
		progname, site->server.hostname);
	ret = 2;
	break;
    case SITE_PROXYLOOKUP:
	printf(
	    _("%s: Error: Could not resolve hostname of proxy server (%s).\n"),
	    progname, site->proxy.hostname);
	ret = 2;
	break;
    case SITE_CONNECT:
	if (site->proxy.hostname) {
	    printf(_("%s: Error: Could not connect to proxy server (%s port %d).\n"),
		   progname, site->proxy.hostname, site->proxy.port);
	} else {
	    printf(_("%s: Error: Could not connect to server (%s port %d).\n"),
		   progname, site->server.hostname, site->server.port);
	}
	ret = 2;
	break;
    case SITE_AUTH:
	printf(_("%s: Error: Could not authorise user on server.\n"),
		progname);
	ret = 2;
	break;
    case SITE_FAILED:
	printf(_("%s: Error: %s\n"), progname, site->last_error);
	ret = 2;
	break;
    case SITE_PROXYAUTH:
	printf(_("%s: Error: Could not authorise user on proxy server (%s).\n"),
		progname, site->proxy.hostname);
	ret = 2;
	break;
    default:
	assert(0);
	ret = 5;
	break;
    }
    return ret;
}

static void init(int argc, char **argv) 
{
    int ret;

    parse_cmdline(argc, argv);

    catch_interrupts();

    if (init_env() == 1) {
	printf(_("%s: Error: Environment variable HOME not set.\n"),
		progname);
	exit(-1);
    }

    ret = init_paths();
    switch (ret) {
    case RC_OPENFILE:
	printf(_("%s: Error: Could not open rcfile: %s\n"), progname, rcfile);
	break;
    case RC_PERMS:
	printf(_("%s: Error: rcfile permissions allow other users to read your rcfile.\n"), progname);
	printf(_("%s: Set the permissions to 0600.\n"), progname);
	break;
    case RC_DIROPEN:
	printf(_("%s: Error: Could not open storage directory: %s\n"), progname, copypath);
	printf(_("%s: You need to create this directory and set the permissions to 0700.\n"), progname);
	break;
    case RC_DIRPERMS:
	printf(_("%s: Error: storage directory permissions incorrect.\n"), progname);
	printf(_("%s: Set the permissions to 0700.\n"), progname);
	break;
    case RC_NETRCPERMS:
	printf(_("%s: Error: ~/.netrc permissions incorrect.\n"), progname);
	printf(_("%s: Set the permissions to 0600.\n"), progname);
	break;
    case 0:
	break;
    default:
	assert(0);
	break;
    }
    if (ret != 0) exit(-1);

    if (init_netrc() == 1) {
	printf(_("%s: Error: Could not parse ~/.netrc.\n"), progname);
	exit(-1);
    }

    init_sites();
}

static int act_on_site(struct site *site, enum action act)
{
    int ret = 0, verify_removed, store_failed = 0;

    /* Set the options */
    site->keep_going = keepgoing;

    switch (act) {
    case action_update:
        if (!site->remote_is_different) {
            if (quiet == 0) {
                printf(_("%s: Nothing to do - no changes found.\n"),
                       progname);
            }
        }
        else if (dry_run) {
            site->driver = &null_driver;
            ret = issue_error(site, act, site_update(site));
        }
        else {
            if (site_open_storage_file(site) == NULL) {
                printf(_("%s: Error: Could not open storage file for writing (%s)\n"
                          "%s: Error: %s\n"
                          "%s: Will not update site `%s'.\n"),
                        progname, site->infofile,
                        progname, strerror(errno),
                        progname, site->name);
                ret = -1;
            }
            else {
                current_site = site;
                upload_total = site->totalchanged + site->totalnew;
                upload_sofar = 0;
                ret = issue_error(site, act, site_update(site));
                /* hope we don't get signalled here */
                current_site = NULL;
                if (write_stored_state(site) && ret == 0)
                    ret = -1;
            }
        }
        break;
    case action_list:
        if (listflat) {
            site_flatlist(stdout, site);
        }
        else {
            list_site_changes(site);
            if (site->state_method != site->stored_state_method) {
                printf(_("%s: Warning: Current state method differs from stored in site `%s'.\n%s: All existing files will appear changed (use catchup?).\n"), progname, site->name, progname);
            }
            if (site->remote_is_different) {
                /* Deleted items left on the server by nodelete
                 * are not updated. */
                int count = site->numchanged + site->nummoved
                    + site->numnew
                    + (site->nodelete ? 0 : site->numdeleted);
                if (count > 1) {
                    printf(_("%s: The remote site needs updating (%d items to update).\n"), progname, count);
                }
                else {
                    printf(_("%s: The remote site needs updating (1 item to update).\n"), progname);
                }
            }
            else {
                printf(_("%s: The remote site does not need updating.\n"), progname);
            }
        }
        ret = site->remote_is_different?1:0;
        break;
    case action_init:
        site_initialize(site);
        if (write_stored_state(site))
            ret = -1;
        else
            printf(_("%s: All the files and directories are marked as NOT updated remotely.\n"), progname);
        break;
    case action_catchup:
        site_catchup(site);
        if (write_stored_state(site))
            ret = -1;
        else
            printf(_("%s: All the files and directories are marked as updated remotely.\n"), progname);
        break;
    case action_fetch:
        ret = site_fetch(site);
        if (ret == SITE_OK)
            store_failed = write_stored_state(site);
        switch (ret) {
        case SITE_FAILED:
            printf(_("%s: Failed to fetch file listing for site `%s':\n"
                     "%s: %s\n"), progname, site->name,
                   progname, site->last_error);
            ret = -1;
            break;
        default:
            ret = issue_error(site, act, ret);
            break;
        }
        if (store_failed)
            ret = -1;
        break;
    case action_verify:
        ret = site_verify(site, &verify_removed);
        switch (ret) {
        case SITE_FAILED:
            printf(_("%s: Failed to fetch file listing to verify site `%s':\n"
                     "%s: %s\n"), progname, site->name,
                   progname, site->last_error);
            ret = -1;
            break;
        case SITE_ERRORS:
            if (verify_removed > 0) {
                printf(_("%s: Verify found %d files missing from server.\n"),
                       progname, verify_removed);
            }
            printf(_("%s: Remote site not synchronized with stored state.\n"), progname);
            break;
        default:
            ret = issue_error(site, act, ret);
            break;
        }
        break;
    case action_synch:
        if (!site->local_is_different) {
            printf(_("%s: Nothing to do - no changes found.\n"), progname);
        }
        else if (site->numunchanged == 0 && site->numdeleted == 0
                 && site->nummoved == 0 && site->numchanged == 0
                 && site->numignored == 0) {
            printf(_("%s: Refusing to delete all local files with a synchronize operation.\n"
                      "%s: Use --update to update the remote site.\n"),
                    progname, progname);
        }
        else {
            ret = issue_error(site, act, site_synch(site));
        }
        break;
    default:
        assert(0);
        ret = -1;
        break;
    }
    return ret;
}


static void usage(void) 
{
    version();
    printf(_("Usage: %s [OPTIONS] [MODE] [sitename]...\n"),
	     progname);
    printf(_("Options: \n"));
#ifdef NE_DEBUGGING
    printf(_(
"  -d, --debug=KEY[,KEY] Turn debugging on for each KEY, which may be:\n"
"     socket, files, rcfile, ftp, http, httpbody, rsh, sftp, xml, xmlparse, cleartext\n"
"     Warning: cleartext displays (normally hidden) passwords in plain text\n"
"  -g, --logfile=FILE    Append debugging messages to FILE (else use stderr)\n"
));
#endif
    printf(_(
"  -r, --rcfile=FILE     Use alternate run control file\n"
"  -p, --storepath=PATH  Use alternate site storage directory\n"
"  -y, --prompting       Request confirmation before making each update\n"
"  -a, --allsites        Perform the operation on ALL defined sites\n"
"  -k, --keep-going      Carry on an update regardless of errors\n"
"  -o, --show-progress   Display total percentage file transfer complete\n"
"  -q, --quiet           Be quiet while performing the operation\n"
"  -qq, --silent         Be silent while perforing the operation\n"
"  -n, --dry-run         Display but do not carry out the operation\n"
"Operation modes:\n"
"  -l, --list            List changes between remote and local sites (default)\n"
"  -ll, --flatlist       Flat list of changes between remote and local sites\n"
"  -v, --view            Display a list of the site definitions\n"
"  -i, --initialize      Mark all files and directories as not updated\n"
"  -f, --fetch           Find out what files are on the remote site\n"
"  -e, --verify          Verify stored state of site matches real remote state\n"
"  -c, --catchup         Mark all files and directories as updated\n"
"  -s, --synchronize     Update the local site from the remote site\n"
"  -u, --update          Update the remote site\n"
"  -h, --help            Display this help message\n"
"  -V, --version         Display version information\n"
"Please send feature requests and bug reports via %s\n"), PACKAGE_BUGREPORT);
}


/* Two-liner version information. */
static void version(void) 
{
    printf(PACKAGE_NAME " " PACKAGE_VERSION ":");
#ifdef USE_FTP
    printf(" FTP");
#ifdef SC_FTP_SSL
    printf(" FTPS");
#endif
#endif /* FTP */
#ifdef USE_DAV
    printf(" WebDAV");
#endif /* USE_DAV */
#ifdef USE_RSH
    printf(" rsh/rcp");
#endif /* USE_RSH */
#ifdef USE_SFTP
    printf(" sftp/ssh");
#endif /* USE_SFTP */
#ifdef NE_DEBUGGING
    printf(", debugging");
#endif
#ifdef __CYGWIN__
    printf(", cygwin");
#else
    printf(", Unix");
#endif /* __CYGWIN__ */
    printf(" platform.\n");
}
