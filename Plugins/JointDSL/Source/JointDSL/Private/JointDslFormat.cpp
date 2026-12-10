//Copyright 2022~2024 DevGrain. All Rights Reserved.

#include "JointDslFormat.h"

#include "JointDslCompiler.h"
#include "JointDslLibrary.h"

UJointDslFormat::UJointDslFormat()
{
	Extensions = {TEXT(".jdsl")};

	//LANGUAGE_VERSION and LANGUAGE_COMPATIBLE_SINCE of Tools/joint_dsl.py, which says when to raise them. Tools/tests checks that they agree.
	FormatVersion = 2;
	CompatibleSinceVersion = 2;

	WriteSupport = EJointFormatWrite::CreateOnly;
}

FJointFormatResult UJointDslFormat::Read_Implementation(const FString& FilePath)
{
	if (UJointDslLibrary::IsVocabularyFile(FilePath))
	{
		FJointFormatResult Result;
		Result.Messages.Emplace(EJointScriptMessageSeverity::Error, FString::Printf(
			TEXT("[%s] is a vocabulary (a file in a _dsl folder): documents import it, and it is not the document of a Joint manager."), *FilePath));
		return Result;
	}

	return FJointDslCompiler::Compile(FilePath);
}

FJointFormatResult UJointDslFormat::Write_Implementation(const FString& Document, const FString& FilePath, const bool bNewFile)
{
	if (!bNewFile)
	{
		FJointFormatResult Result;
		Result.ErrorCode = EJointScriptErrorCode::InvalidInput;
		Result.Messages.Emplace(EJointScriptMessageSeverity::Error, FString::Printf(
			TEXT("[%s] exists. A .jdsl file is written by people and is never written over from a Joint manager: edit it, or write a new file."), *FilePath));
		return Result;
	}

	return FJointDslCompiler::Decompile(Document, FilePath);
}

bool UJointDslFormat::IsDocument_Implementation(const FString& FilePath) const
{
	return !UJointDslLibrary::IsVocabularyFile(FilePath);
}
