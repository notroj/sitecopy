dnl   This file is free software; you can redistribute it and/or
dnl   modify it under the terms of the GNU Library General Public
dnl   License as published by the Free Software Foundation; either
dnl   version 2 of the License, or (at your option) any later version.

dnl   This library is distributed in the hope that it will be useful,
dnl   but WITHOUT ANY WARRANTY; without even the implied warranty of
dnl   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
dnl   Library General Public License for more details.

dnl  You should have received a copy of the GNU Library General Public License
dnl   along with this library; see the file COPYING.LIB.  If not, write to
dnl   the Free Software Foundation, Inc., 59 Temple Place - Suite 330,
dnl   Boston, MA 02111-1307, USA.        

dnl This configure script is:
dnl  Copyright (C) 2000-2008 Joe Orton (joe@manyfish.co.uk)
dnl Portions are:
dnl  Copyright (C) 1994, 1995, 1996, 1997, 1998 Free Software Foundation, Inc.
dnl  Copyright (C) 1997 Janos Farkas (chexum@shadow.banki.hu)
dnl

dnl Extract the version (sans LF) from .version, created at release-time.
m4_define(sc_version, m4_translit(m4_include(.version), [
]))

AC_INIT([sitecopy], [sc_version], [https://github.com/notroj/sitecopy],,[https://notroj.github.io/sitecopy/])

AC_CONFIG_SRCDIR(src/sites.c)
AC_CONFIG_HEADERS(config.h)
AC_CONFIG_MACRO_DIRS([m4 neon/macros])

EXTRAOBJS=""
proto_msg=""
top_builddir=`pwd`
PACKAGE=sitecopy

dnl Optional features

AC_ARG_ENABLE(ftp,
 AS_HELP_STRING([--disable-ftp], [disable FTP support]),,
 [enable_ftp=yes])
AC_ARG_ENABLE(webdav,
 AS_HELP_STRING([--disable-webdav], [disable WebDAV support]),,
 [enable_webdav=yes])
AC_ARG_ENABLE(rsh,
 AS_HELP_STRING([--disable-rsh], [disable rsh/rcp support]),,
 [enable_rsh=yes])

dnl Check for programs

AC_PROG_CC
dnl Must come before any check, so that the whole package is built
dnl with the same feature test macros and a 64-bit off_t where the
dnl platform needs to be asked for one.
AC_USE_SYSTEM_EXTENSIONS
AC_SYS_LARGEFILE
AC_PROG_MAKE_SET
AC_PROG_INSTALL
AC_PROG_MKDIR_P
AC_C_INLINE
AC_C_CONST

AC_EXEEXT

if test "$enable_ftp" = "yes"; then
	EXTRAOBJS="$EXTRAOBJS src/ftp.o src/ftpdriver.o"
	proto_msg="FTP"
	AC_DEFINE(USE_FTP, 1, [Define to compile the FTP protocol driver])
fi

if test "$enable_webdav" = "yes"; then
    # Add the required DAV objects to NEONOBJS
    proto_msg="WebDAV ${proto_msg}"
    EXTRAOBJS="$EXTRAOBJS src/davdriver.o"
    AC_DEFINE(USE_DAV, 1, [Define to compile the WebDAV protocol driver])
fi

# XML parser support is always required
NEON_NEED_XML_PARSER=yes

if test "$enable_rsh" = "yes"; then
    EXTRAOBJS="$EXTRAOBJS src/rshdriver.o"
    proto_msg="rsh/rcp ${proto_msg}"
    AC_DEFINE(USE_RSH, 1, [Define to compile the rsh/rcp protocol driver])
fi

AC_ARG_ENABLE(sftp,
 AS_HELP_STRING([--disable-sftp], [disable sftp/ssh support]),,
 [enable_sftp=no
  AC_CHECK_FUNCS([socketpair pipe], [enable_sftp=yes; break])
 ])

if test "$enable_sftp" = "yes"; then
    EXTRAOBJS="$EXTRAOBJS src/sftpdriver.o"
    proto_msg="sftp/ssh ${proto_msg}"
    AC_DEFINE([USE_SFTP], 1, [Define to compile the sftp/ssh protocol driver])
fi

NEON_DEBUG()

dnl Check for library functions

AC_CACHE_CHECK([for GNU fnmatch], [sc_cv_gnu_fnmatch], [
AC_COMPILE_IFELSE([AC_LANG_PROGRAM([[#include <fnmatch.h>]], [[int flags = FNM_LEADING_DIR;]])], 
[sc_cv_gnu_fnmatch=yes], [sc_cv_gnu_fnmatch=no])])

if test "$sc_cv_gnu_fnmatch" = "no"; then
   AC_LIBOBJ(lib/fnmatch)
fi

dnl Used to parse a file size, which may not fit in a long.
AC_CHECK_FUNCS([strtoll strtoq], [break])

dnl Used to catch SIGINT without restarting interrupted reads.
AC_CHECK_FUNCS([sigaction])

NEON_WITH_LIBS

m4_ifndef([NE_MINIMUM_VERSION],
        [AC_FATAL([NE_MINIMUM_VERSION macro from neon>=0.34.x required to build.])])

NE_MINIMUM_VERSION(0, 29)

dnl Don't enable zlib or ACL support in neon
NEON_WITHOUT_ZLIB
NEON_WITHOUT_ACL

AC_PROVIDE([NE_SNPRINTF])

NEON_VPATH_BUNDLED(['$(top_srcdir)/neon/src'], [neon/src], [
 NEON_NORMAL_BUILD
 NEON_XML_PARSER
 TARGET_DEPS=neon/src/libneon.a
])
AC_SUBST(TARGET_DEPS)

dnl Check for getopt_long
AC_CHECK_FUNC(getopt_long,,[AC_LIBOBJ(lib/getopt)
AC_LIBOBJ(lib/getopt1)])

dnl Check for stuff
AC_CHECK_FUNCS(setlocale nl_langinfo)

AC_CHECK_HEADERS(stdarg.h string.h strings.h sys/time.h regex.h \
	locale.h langinfo.h stdlib.h unistd.h limits.h sys/select.h fcntl.h \
	sys/ioctl.h)

dnl Used for the length argument of getsockname and friends.
AC_CHECK_TYPES([socklen_t],,
 [AC_DEFINE([socklen_t], [int],
            [Define to the type of the length argument of getsockname])],
 [#include <sys/types.h>
#include <sys/socket.h>])

XGETTEXT_EXTRA_OPTIONS=--from-code=UTF-8

dnl Keep this at the oldest gettext whose infrastructure autopoint
dnl must install; it must be <= the gettext of every build platform.
AM_GNU_GETTEXT_VERSION([0.21])
AM_GNU_GETTEXT([external])

BUILD_INCLUDED_LIBINTL=no
AC_SUBST(BUILD_INCLUDED_LIBINTL)

if test "$USE_NLS" = "yes"; then
    if test "$USE_INCLUDED_LIBINTL" = "yes"; then
	nls_msg="Built using included libintl"
        CPPFLAGS="$CPPFLAGS -I\$(top_builddir)/intl"
    else
	nls_msg="Built using native support"
    fi
else
    nls_msg="Not built"
fi

NEON_WARNINGS

dnl FTP over TLS needs neon 0.37 or later built with SSL support; this
dnl is the SC_FTP_SSL condition in src/common.h.
sc_ftp_ssl=no
if test "x$NE_FLAG_SSL" = "xyes"; then
    if test "$NE_VERSION_MAJOR" -gt 0 || test "$NE_VERSION_MINOR" -ge 37; then
        sc_ftp_ssl=yes
    fi
fi

if test "$sc_ftp_ssl" = "yes"; then
    sc_ftp_ssl_msg="Supported"
else
    sc_ftp_ssl_msg="NOT supported (needs neon 0.37 or later with SSL)"
fi

dnl --------------------------------
dnl FE configuration
dnl --------------------------------

# Console front end
EXTRAOBJS="$EXTRAOBJS src/console_fe.o"
AC_LIBOBJ(lib/rpmatch)
AC_LIBOBJ(lib/yesno)

# This goes in CPPFLAGS so libneon/Makefile can pick up config.h
CPPFLAGS="$CPPFLAGS -I\$(top_builddir)"

dnl Makefile substitutions

AC_SUBST(EXTRAOBJS)

AC_CONFIG_FILES([Makefile po/Makefile.in])
AC_CONFIG_COMMANDS([source-directories],
  [for f in neon neon/src src; do test -d $f || mkdir $f; done])

AC_OUTPUT

AC_MSG_NOTICE([Configured sitecopy $PACKAGE_VERSION:

  Install prefix:        ${prefix}
  Compiler:              ${CC}
  Supported protocols:   ${proto_msg}
  neon library:          ${neon_library_message}
  XML Parser:            ${neon_xml_parser_message}
  SSL library:		 ${ne_SSL_message}
  FTP over TLS:          ${sc_ftp_ssl_msg}
  Internationalization:  ${nls_msg}
])

if test "$enable_ftp" = "yes" && test "$sc_ftp_ssl" = "no"; then
   AC_MSG_WARN([FTP over TLS ("ftp secure", ftps:// URLs) will NOT be
supported, since it needs neon 0.37 or later built with SSL support;
this build is using ${neon_library_message}.])
fi
